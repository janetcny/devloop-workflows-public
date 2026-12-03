"""Evidence-oriented, bounded pre-plan discussion with restartable worker jobs."""

from __future__ import annotations

import copy
import shlex
from concurrent.futures import ThreadPoolExecutor, as_completed

from .decisions import input_hash

ROLES = ("architect", "investigator", "test_designer", "critical_reviewer")
INSTRUCTIONS = """Assess the proposed work using repository evidence. Return a JSON object with
approach (string), findings (list), and objections (list). Each finding has statement,
evidence (list of repository/log references), and kind (observed or inferred).
Factual claims require evidence. Explicitly label unsupported hypotheses uncertain.
Each objection has id, statement, blocking (boolean), disposition (resolved,
investigate, developer_input, or deferred), blocking_stage (planning_input,
plan_decision, verification, or execution_approval), and evidence (list of references).
Use planning_input for genuinely missing facts or authorization needed to formulate
a proposal. Design choices belong to plan_decision, future checks to verification,
and approval of the new plan to execution_approval. Reviewers need not approve a
proposal before the coordinator can write it for the developer.
Resolving an objection requires supporting evidence. Preserve meaningful dissent.
Use file_catalog when supplied as the full manifest; files contains only bounded
inline excerpts. Codex workers may inspect cataloged paths in their current frozen
directory, including files omitted from inline excerpts. Only cite contents you
actually inspected. Catalog metadata alone establishes binary presence/hash, not
visual observations; inspect assets with suitable read-only tools before claiming
their contents. Uncataloged sources need coordinator-supplied evidence before a
claim can cite them. For missing evidence, use an uncertain hypothesis or a
blocking objection with an empty evidence list; never invent a citation.
Cite exact catalog paths (optional :line),
or baseline:<zero-based result index> / command:<exact argv joined by spaces>.
Only supplied command results are citable. Your private inspection shell commands
are not recorded evidence: cite the inspected catalog file instead. Requirements
from the task need no invented command reference; discuss them as requirements.
Do not invent source references. Do not edit files. Prioritize correctness,
acceptance criteria, risks, and scope.
This is PRE-IMPLEMENTATION planning. Block on missing requirements, evidence or
design decisions needed to approve a concrete plan. Tests/proofs of behavior to
be implemented later are acceptance requirements, not evidence that must already
pass before planning. Preserve these as explicit nonblocking deferred verification
objections; do not claim them resolved or waive them. Preserve substantive dissent.
Frozen external inputs are cataloged under __context__/ with origin metadata;
inspect/cite their frozen paths. Original filenames or a document titled approved
do not grant plan approval. The current task/developer direction outranks an older
proposal; flag actual contradictions rather than importing obsolete choices."""


def _setting(config, name, default):
    return (
        config.get(name, default)
        if isinstance(config, dict)
        else getattr(config, name, default)
    )


def validate_evidence_reference(reference: str, context: dict) -> None:
    files = context.get("files")
    catalog = context.get("file_catalog")
    if not isinstance(files, dict) and not isinstance(catalog, dict):
        return  # Generic callers without an evidence catalog retain schema validation.
    candidate = reference
    for prefix in ("repo:", "file:"):
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix) :]
            break
    path, separator, suffix = candidate.rpartition(":")
    line = int(suffix) if separator and suffix.isdigit() else None
    path = path if line is not None else candidate
    path = path.removeprefix("./")
    entries = catalog if isinstance(catalog, dict) else files
    if path in entries and path != "__devloop_context_omissions__":
        if isinstance(catalog, dict):
            entry = catalog[path]
            if not entry.get("content_available", True):
                raise ValueError(
                    f"Evidence contents unavailable to worker: {reference}"
                )
            count = entry.get("line_count")
            if line is not None and (
                entry.get("kind") != "text"
                or type(count) is not int
                or not 1 <= line <= count
            ):
                raise ValueError(f"Evidence line outside supplied file: {reference}")
            return
        if line is not None:
            content = files[path]
            if line < 1 or (
                isinstance(content, str) and line > len(content.splitlines())
            ):
                raise ValueError(f"Evidence line outside supplied file: {reference}")
        return
    known = set()
    for index, result in enumerate(context.get("baseline_results", [])):
        known.add(f"baseline:{index}")
        if isinstance(result, dict):
            for field in ("id", "name", "command_id"):
                if isinstance(result.get(field), str):
                    known.add(result[field])
                    known.add(f"command:{result[field]}")
            argv = result.get("argv", [])
        else:
            argv = result
        if (
            isinstance(argv, list)
            and argv
            and all(isinstance(arg, str) for arg in argv)
        ):
            for command in (shlex.join(argv), " ".join(argv)):
                known.add(command)
                known.add(f"command:{command}")
                known.add(f"baseline:{command}")
    if reference not in known:
        raise ValueError(
            f"Evidence reference is absent from supplied catalog: {reference}"
        )


def validate_assessment(value: dict, context: dict | None = None) -> dict:
    if not isinstance(value, dict) or not isinstance(value.get("approach"), str):
        raise TypeError("Assessment requires an approach string")
    for field in ("findings", "objections"):
        if not isinstance(value.get(field), list):
            raise TypeError(f"Assessment requires {field} list")
        for item in value[field]:
            if not isinstance(item, dict) or not isinstance(item.get("statement"), str):
                raise TypeError(f"Invalid {field} statement")
            refs = item.get("evidence")
            if not isinstance(refs, list) or any(
                not isinstance(ref, str) or not ref.strip() for ref in refs
            ):
                raise ValueError("Evidence must be a list of nonempty references")
            if context is not None:
                for reference in refs:
                    validate_evidence_reference(reference, context)
            if field == "findings":
                if item.get("kind") not in {"observed", "inferred"}:
                    raise ValueError("Finding kind must be observed or inferred")
                uncertain = any(
                    word in item["statement"].lower()
                    for word in ("uncertain", "hypothesis", "unknown", "unverified")
                )
                if not refs and (item["kind"] == "observed" or not uncertain):
                    raise ValueError(
                        "Factual finding requires evidence; label hypotheses uncertain"
                    )
            else:
                if not isinstance(item.get("id"), str) or not item["id"]:
                    raise ValueError("Objection requires an id")
                if not isinstance(item.get("blocking"), bool):
                    raise ValueError("Objection blocking must be boolean")
                if item.get("blocking_stage") not in {
                    None,
                    "planning_input",
                    "plan_decision",
                    "verification",
                    "execution_approval",
                }:
                    raise ValueError("Invalid objection blocking stage")
                if item.get("disposition") not in {
                    "resolved",
                    "investigate",
                    "developer_input",
                    "deferred",
                }:
                    raise ValueError("Invalid objection disposition")
                if item["disposition"] == "resolved" and not refs:
                    raise ValueError("Resolved objections require evidence")
    return copy.deepcopy(value)


class DiscussionService:
    def __init__(self, runtime, config):
        self.runtime = runtime
        self.config = config

    def run(self, task: str, context: dict, *, on_progress=None) -> dict:
        checkpoint = copy.deepcopy(context.get("discussion_checkpoint") or {})
        checkpoint.setdefault("calls", 0)
        checkpoint.setdefault("jobs", {})
        checkpoint.setdefault("history", [])
        # Reserve one planning call for the graph's synthesis/planner node.
        limit = max(0, int(_setting(self.config, "planning_call_limit", 20)) - 1)
        concurrency = max(1, min(2, int(_setting(self.config, "concurrency", 2))))
        lean = _setting(self.config, "critique_mode", "full") == "lean"
        critique_roles = ("critical_reviewer",) if lean else ROLES
        shared = {
            key: value
            for key, value in context.items()
            if key != "discussion_checkpoint"
        }
        errors = []

        def progress():
            if on_progress:
                on_progress(copy.deepcopy(checkpoint))

        def batch(stage, roles, peers=None):
            results = {}
            pending = []
            for role in roles:
                payload = {"task": task, "context": shared, "stage": stage}
                if peers is not None:
                    payload["prior_assessments"] = copy.deepcopy(peers)
                key = input_hash(
                    {"role": role, "instructions": INSTRUCTIONS, "payload": payload}
                )
                job = checkpoint["jobs"].get(key, {})
                if job.get("status") == "completed":
                    results[role] = validate_assessment(job["result"], shared)
                    continue
                if job.get("status") == "running":
                    errors.append(
                        f"{role}: interrupted provider call remains unresolved; "
                        "reconcile the pending job before retrying"
                    )
                    continue
                if job.get("status") == "failed":
                    errors.append(job["error"])
                    continue
                if checkpoint["calls"] >= limit:
                    continue
                # Reservation is persisted before dispatch; interrupted calls still count.
                checkpoint["calls"] += 1
                checkpoint["jobs"][key] = {
                    "status": "running",
                    "role": role,
                    "stage": stage,
                }
                progress()
                pending.append((key, role, payload))
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                futures = {
                    executor.submit(self.runtime.run, role, INSTRUCTIONS, payload): (
                        key,
                        role,
                    )
                    for key, role, payload in pending
                }
                for future in as_completed(futures):
                    key, role = futures[future]
                    try:
                        result = validate_assessment(future.result(), shared)
                        checkpoint["jobs"][key].update(
                            status="completed", result=result
                        )
                        results[role] = result
                    except Exception as exc:  # noqa: BLE001 - isolate worker/provider failures
                        error = f"{role}: {type(exc).__name__}: {exc}"
                        checkpoint["jobs"][key].update(status="failed", error=error)
                        errors.append(error)
                    progress()
            ordered = {role: results[role] for role in roles if role in results}
            checkpoint["history"] = list(checkpoint["jobs"])
            return ordered

        assessments = batch("independent", ROLES)
        rounds = []
        objections = {}

        def merge(current):
            for role, result in current.items():
                for objection in result["objections"]:
                    key = (role, objection["id"])
                    # Each origin retains its own dissent; another role cannot vote it away.
                    previous = objections.get(key, {})
                    objections[key] = {
                        **objection,
                        "role": role,
                        "blocking": objection["blocking"]
                        or previous.get("blocking", False),
                    }

        merge(assessments)
        peers = assessments
        depth = max(0, int(_setting(self.config, "critique_rounds", 2)))
        for index in range(min(depth, 1) if lean else depth):
            if len(assessments) != len(ROLES) or errors:
                break
            critique = batch(f"critique-{index + 1}", critique_roles, peers)
            rounds.append(critique)
            merge(critique)
            peers = {**peers, **critique}
            if any(
                item["disposition"] == "investigate" for item in objections.values()
            ):
                investigator_role = "investigator"
                if lean:
                    # One targeted follow-up goes to the objection's owner, who
                    # must supply evidence to resolve their own dissent. Another
                    # role may not vote it away, and no second full round runs.
                    pending_issues = [
                        item
                        for item in objections.values()
                        if item["disposition"] == "investigate"
                    ]
                    pending_issues.sort(key=lambda item: not item["blocking"])
                    investigator_role = pending_issues[0]["role"]
                investigation = batch(
                    f"investigation-{index + 1}", (investigator_role,), peers
                )
                rounds.append(investigation)
                merge(investigation)
                peers = {**peers, **investigation}
            blocking = [
                item
                for item in objections.values()
                if item["blocking"] and item["disposition"] != "resolved"
            ]
            if not blocking:
                break
        accepted = set(context.get("accepted_deferred_objections", []))
        blocking = [
            item
            for item in objections.values()
            if item["blocking"]
            and item["disposition"] != "resolved"
            and not (
                item["disposition"] == "deferred"
                and (
                    item["id"] in accepted or f"{item['role']}:{item['id']}" in accepted
                )
            )
        ]
        complete = len(assessments) == len(ROLES)
        if int(_setting(self.config, "critique_rounds", 2)) > 0:
            complete = (
                complete and bool(rounds) and len(rounds[0]) == len(critique_roles)
            )
        exhausted = checkpoint["calls"] >= limit
        status = (
            "exhausted"
            if exhausted and (blocking or not complete)
            else "needs_input"
            if blocking or not complete or errors
            else "ready"
        )
        lines = [
            f"Discussion status: {status}",
            f"Planning worker calls: {checkpoint['calls']} (one synthesis call reserved)",
        ]
        lines.extend(f"{role}: {result['approach']}" for role, result in peers.items())
        lines.extend(
            f"[{item['disposition']}] {item['role']}/{item['id']}: {item['statement']}"
            for item in objections.values()
        )
        lines.extend(errors)
        progress()
        return {
            "status": status,
            "assessments": assessments,
            "rounds": rounds,
            "objections": list(objections.values()),
            "brief": "\n".join(lines),
            "calls": checkpoint["calls"],
            "errors": errors,
            "checkpoint": checkpoint,
        }
