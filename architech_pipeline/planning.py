"""Draft readiness is distinct from consensus, approval and execution readiness."""

import copy

from .discussion import ROLES, validate_assessment, validate_evidence_reference
from .tracker import validate_path


def normalize_plan_checks(result: dict) -> dict:
    """Losslessly flatten the unambiguous [program, argv-tail] representation.

    No shell parsing, string splitting, argument removal or command rewriting.
    All other malformed encodings remain rejected by ordinary task validation.
    """
    result = copy.deepcopy(result)
    for task in result.get("tasks", []):
        if not isinstance(task, dict) or not isinstance(task.get("checks"), list):
            continue
        task["checks"] = [
            [check[0], *check[1]]
            if isinstance(check, list)
            and len(check) == 2
            and isinstance(check[0], str)
            and isinstance(check[1], list)
            and all(isinstance(arg, str) for arg in check[1])
            else check
            for check in task["checks"]
        ]
    return result


def can_synthesize(discussion: dict, config, context: dict | None = None) -> bool:
    assessments = discussion.get("assessments", {})
    if set(assessments) != set(ROLES) or discussion.get("errors"):
        return False
    rounds = discussion.get("rounds", [])
    if config.critique_rounds:
        expected = (
            {"critical_reviewer"} if config.critique_mode == "lean" else set(ROLES)
        )
        if not rounds or set(rounds[0]) != expected:
            return False
    for group in [assessments, *rounds]:
        for value in group.values():
            validate_assessment(value, context)
    return True


def required_objections(discussion: dict) -> list[dict]:
    return [
        dict(item, key=f"{item['role']}:{item['id']}")
        for item in discussion.get("objections", [])
        if item["blocking"] and item["disposition"] != "resolved"
    ]


def validate_plan_responses(
    result: dict, discussion: dict, tasks: list[dict], context: dict
) -> tuple[list, list]:
    required = {item["key"]: item for item in required_objections(discussion)}
    responses = result.get("objection_resolutions", [])
    if not isinstance(responses, list):
        raise TypeError("objection_resolutions must be a list")
    task_ids = {item["id"] for item in tasks}
    seen = set()
    for response in responses:
        if not isinstance(response, dict) or set(response) != {
            "key",
            "disposition",
            "proposal",
            "rationale",
            "evidence",
            "task_ids",
        }:
            raise ValueError(
                "Each objection response requires key, disposition, proposal, rationale, evidence and task_ids"
            )
        key = response["key"]
        if not isinstance(key, str) or key not in required or key in seen:
            raise ValueError(
                "Objection responses must cover known objections exactly once"
            )
        seen.add(key)
        if response["disposition"] not in {
            "proposed_decision",
            "verification_requirement",
            "approval_gate",
            "needs_input",
        }:
            raise ValueError("Invalid plan-objection disposition")
        if (
            required[key].get("blocking_stage") == "planning_input"
            and response["disposition"] != "needs_input"
        ):
            raise ValueError(
                "A factual planning-input blocker cannot be relabeled as a design decision"
            )
        if (
            required[key].get("blocking_stage") == "execution_approval"
            and response["disposition"] != "approval_gate"
        ):
            raise ValueError(
                "Execution approval must remain an explicit developer gate"
            )
        if required[key].get("blocking_stage") == "verification" and response[
            "disposition"
        ] not in {"verification_requirement", "needs_input"}:
            raise ValueError(
                "Future verification requirements cannot be waived by a design proposal"
            )
        if any(
            not isinstance(response[field], str) or not response[field].strip()
            for field in ("proposal", "rationale")
        ):
            raise ValueError(
                "Objection responses need concrete proposals and rationale"
            )
        if not isinstance(response["evidence"], list) or any(
            not isinstance(ref, str) or not ref.strip() for ref in response["evidence"]
        ):
            raise ValueError("Plan response evidence must be a list of references")
        for reference in response["evidence"]:
            validate_evidence_reference(reference, context)
        related = response["task_ids"]
        if not isinstance(related, list) or any(
            not isinstance(identifier, str) or identifier not in task_ids
            for identifier in related
        ):
            raise ValueError("Plan responses refer to unknown implementation tasks")
        if (
            response["disposition"] in {"proposed_decision", "verification_requirement"}
            and not related
        ):
            raise ValueError(
                "Proposed changes and verification requirements must map to tracked tasks"
            )
    if seen != set(required):
        raise ValueError(
            "Every blocking review objection needs an explicit plan response"
        )

    operations = result.get("file_operations", [])
    if not isinstance(operations, list):
        raise TypeError("file_operations must be a list")
    catalog = context.get("file_catalog", {})
    by_id = {item["id"]: item for item in tasks}
    destinations = set()
    for operation in operations:
        if not isinstance(operation, dict) or set(operation) != {
            "source",
            "destination",
            "action",
            "task_id",
            "allowed_metadata_edits",
        }:
            raise ValueError(
                "File operation requires source, destination, action, task_id and allowed_metadata_edits"
            )
        source, action = operation["source"], operation["action"]
        if not isinstance(source, str) or source not in catalog:
            raise ValueError("File-operation source must be cataloged frozen evidence")
        if action not in {
            "copy_text",
            "adapt_text",
            "preserve",
            "reference_only",
            "not_selected",
        }:
            raise ValueError("Invalid file-operation action")
        edits = operation["allowed_metadata_edits"]
        if not isinstance(edits, list) or any(
            not isinstance(item, str) or not item.strip() for item in edits
        ):
            raise ValueError("Allowed metadata edits must be explicit strings")
        if action != "adapt_text" and edits:
            raise ValueError("Only adapt_text operations may specify metadata edits")
        destination = operation["destination"]
        if action in {"copy_text", "adapt_text"}:
            validate_path(destination)
            if catalog[source]["kind"] != "text" or not catalog[source].get(
                "content_available", True
            ):
                raise ValueError(
                    "Text imports require readable text evidence; binary assets remain frozen references"
                )
            task = by_id.get(operation["task_id"])
            if (
                not task
                or destination not in task["allowed_paths"]
                or destination in destinations
            ):
                raise ValueError(
                    "Import destination must be unique and bound to an approved task path"
                )
            destinations.add(destination)
        elif operation["task_id"] is not None or destination is not None:
            raise ValueError(
                "Preserved/reference assets are read-only and have no task destination"
            )
    external_sources = {name for name in catalog if name.startswith("__context__/")}
    if external_sources - {operation["source"] for operation in operations}:
        raise ValueError(
            "The file manifest must explicitly account for every supplied external file"
        )
    return responses, operations


def render_plan_handoff(responses: list[dict], operations: list[dict]) -> str:
    if not responses and not operations:
        return ""
    lines = [
        "",
        "## Proposed decisions and review handoff",
        "",
        "All decisions below are proposals awaiting developer approval. Original objections remain in the review record.",
        "",
    ]
    for item in responses:
        lines.extend(
            [
                f"### {item['key']} — {item['disposition']}",
                item["proposal"],
                f"Rationale: {item['rationale']}",
                f"Tracked tasks: {', '.join(item['task_ids']) or 'approval/input gate'}",
                f"Evidence: {', '.join(item['evidence']) or 'proposal; no new factual evidence claimed'}",
                "",
            ]
        )
    if operations:
        lines.extend(
            [
                "## Exact frozen-source file manifest",
                "",
                "| Action | Frozen source | Working-copy destination | Task | Permitted metadata edits |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for operation in operations:
            values = [
                operation["action"],
                operation["source"],
                operation["destination"] or "none; read-only",
                operation["task_id"] or "none",
                "; ".join(operation["allowed_metadata_edits"]) or "none",
            ]
            lines.append(
                "| "
                + " | ".join(
                    value.replace("|", "\\|").replace("\n", " ") for value in values
                )
                + " |"
            )
    return "\n".join(lines) + "\n"
