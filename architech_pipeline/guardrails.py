"""Proportional planning rules and deterministic, evidence-limited checks."""

import copy
import json
from pathlib import PurePosixPath

from .tracker import validate_path

PLANNING_RULES = (
    "Deliver the smallest coherent change that satisfies the request. Every task "
    "must map to a requested outcome or necessary verification. Prefer existing "
    "patterns and dependencies; justify new dependencies or abstractions. Split "
    "only into independently verifiable, working increments. Keep unrelated cleanup "
    "and optional improvements as follow-ups. Propose unresolved design choices "
    "in the plan; ask for input only when a missing fact prevents a responsible "
    "proposal. Stop when the approved acceptance criteria are met. "
)

IMPLEMENTATION_RULES = (
    "Keep implementation proportional to the approved request. Do not add "
    "speculative infrastructure, unrelated cleanup, dependencies or behavior. "
    "Report a necessary material scope change for replanning instead of applying "
    "it. Routine choices within the approved contract need no extra approval. "
    "Optional improvements are follow-ups, not reasons to continue after acceptance. "
)


def task_contract(task):
    """Exclude runtime status/evidence when comparing approved work."""
    return {
        key: task.get(key, [] if key in {"manual_checks", "dependencies"} else None)
        for key in (
            "id",
            "title",
            "dependencies",
            "allowed_paths",
            "acceptance_criteria",
            "checks",
            "manual_checks",
            "specialist",
            "request_basis",
        )
    }


def revision_changes(previous, tasks, retired=()):
    before = {t["id"]: t for t in previous}
    after = {t["id"]: t for t in tasks}
    for task in retired:
        if task["id"] in after and task_contract(task) != task_contract(
            after[task["id"]]
        ):
            raise ValueError(
                "Retired task IDs cannot be reassigned to different work; create a new ID"
            )
    for old_id, old in before.items():
        for new_id, new in after.items():
            if old_id != new_id and all(
                old.get(k) == new.get(k)
                for k in ("title", "allowed_paths", "acceptance_criteria")
            ):
                raise ValueError(
                    f"Preserve stable task ID {old_id}; do not rename it to {new_id}"
                )
    return {
        "added": sorted(after.keys() - before.keys()),
        "removed": sorted(before.keys() - after.keys()),
        "changed": sorted(
            k
            for k in before.keys() & after.keys()
            if task_contract(before[k]) != task_contract(after[k])
        ),
        "previous_total": len(before),
        "proposed_total": len(after),
    }


def inspect_plan(tasks, commands=(), design_changes=()):
    """Mechanical warnings, not an extra model review or proof of necessity.

    Legacy plans remain usable. Missing linkage is explicitly unassessed rather
    than guessed from keyword overlap with the request. Approval acknowledges
    advisory warnings; malformed declarations remain errors.
    """
    warnings = []
    seen = {}
    allowed = {p for task in tasks for p in task["allowed_paths"]}
    for task in tasks:
        basis = task.get("request_basis")
        if basis is not None and (not isinstance(basis, str) or not basis.strip()):
            raise ValueError(
                "request_basis must explain the requested outcome or necessary verification"
            )
        if not basis:
            warnings.append(
                {
                    "task_id": task["id"],
                    "rule": "outcome_linkage",
                    "detail": "Requested-outcome linkage not supplied; confirm necessity at approval",
                }
            )
        criteria = task["acceptance_criteria"]
        if len(set(criteria)) != len(criteria):
            warnings.append(
                {
                    "task_id": task["id"],
                    "rule": "duplicate_criteria",
                    "detail": "Consolidate duplicate acceptance criteria",
                }
            )
        identity = json.dumps([sorted(task["allowed_paths"]), sorted(set(criteria))])
        if identity in seen:
            warnings.append(
                {
                    "task_id": task["id"],
                    "rule": "possible_fragmentation",
                    "detail": f"Same paths and criteria as {seen[identity]}; explain a coherent split or combine",
                }
            )
        seen[identity] = task["id"]
    argv = [tuple(c["argv"]) for c in commands]
    if len(set(argv)) != len(argv):
        warnings.append(
            {
                "task_id": None,
                "rule": "duplicate_checks",
                "detail": "Duplicate plan commands; retain required checks but consolidate duplicate declarations",
            }
        )
    if not isinstance(design_changes, (list, tuple)):
        raise TypeError("design_changes must be a list")
    for change in design_changes:
        if (
            not isinstance(change, dict)
            or set(change) != {"kind", "description", "reason", "paths"}
            or change["kind"] not in {"dependency", "abstraction"}
            or any(
                not isinstance(change[k], str) or not change[k].strip()
                for k in ("description", "reason")
            )
            or not isinstance(change["paths"], list)
            or not change["paths"]
        ):
            raise ValueError(
                "Design changes require dependency/abstraction kind, description, reason and paths"
            )
        for path in change["paths"]:
            validate_path(path)
            if path not in allowed:
                raise ValueError(
                    "Design-change paths must belong to a tracked work item"
                )
    return {
        "warnings": warnings,
        "design_changes": copy.deepcopy(list(design_changes)),
        "note": "Mechanical checks flag complexity; a supplied rationale is not proof of necessity. Existing scope, verification and approval gates remain mandatory.",
    }


def dependency_change_paths(changes, before):
    """Conservative manifest fence; inspect declarations rather than all TOML edits."""
    import tomllib

    def dependencies(path, content):
        if content is None:
            return None
        name = PurePosixPath(path).name
        if name == "pyproject.toml":
            value = tomllib.loads(content)
            project = value.get("project", {})
            poetry = value.get("tool", {}).get("poetry", {})
            return [
                project.get("dependencies"),
                project.get("optional-dependencies"),
                value.get("build-system", {}).get("requires"),
                poetry.get("dependencies"),
                poetry.get("group"),
                poetry.get("dev-dependencies"),
            ]
        if name == "package.json":
            value = json.loads(content)
            return [
                value.get(k)
                for k in (
                    "dependencies",
                    "devDependencies",
                    "peerDependencies",
                    "optionalDependencies",
                )
            ]
        if name.startswith("requirements") and name.endswith((".txt", ".in")):
            return sorted(
                line.strip()
                for line in content.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            )
        return None

    paths = []
    for change in changes:
        path = change["path"]
        old, new = before.get(path), change["content"]
        try:
            different = dependencies(path, old) != dependencies(path, new)
        except (ValueError, TypeError):
            # A broken manifest is not a way around the dependency fence.
            different = old != new
        if different:
            paths.append(path)
    return paths


def dependency_manifest(path):
    name = PurePosixPath(path).name
    return name in {"pyproject.toml", "package.json"} or (
        name.startswith("requirements") and name.endswith((".txt", ".in"))
    )


def undeclared_dependencies(changes, before, declarations):
    declared = {
        p for d in declarations if d["kind"] == "dependency" for p in d["paths"]
    }
    return sorted(set(dependency_change_paths(changes, before)) - declared)


def linear_scope(plan):
    """Optional structured scope for older linear plans; mandatory in new prompts."""
    from .legacy import text_list

    blocks, current = [], None
    for line in plan.splitlines():
        if line.strip() == "```scope":
            if current is not None:
                raise ValueError("Nested scope block")
            current = []
        elif current is not None and line.strip() == "```":
            blocks.append("\n".join(current))
            current = None
        elif current is not None:
            current.append(line)
    if not blocks and current is None:
        return None
    if current is not None or len(blocks) != 1:
        raise ValueError("Use exactly one closed scope block")
    value = json.loads(blocks[0])
    if not isinstance(value, dict) or set(value) != {
        "allowed_paths",
        "acceptance_criteria",
        "design_changes",
    }:
        raise ValueError(
            "Scope requires allowed_paths, acceptance_criteria and design_changes"
        )
    paths = text_list(value["allowed_paths"], "allowed_paths")
    criteria = text_list(value["acceptance_criteria"], "acceptance_criteria")
    if not paths or not criteria:
        raise ValueError("Scope needs explicit paths and acceptance criteria")
    for path in paths:
        validate_path(path)
    inspect_plan(
        [{"id": "scope", "allowed_paths": paths, "acceptance_criteria": criteria}],
        design_changes=value["design_changes"],
    )
    return {**value, "allowed_paths": paths, "acceptance_criteria": criteria}
