"""Durable coordinator: models propose; the graph owns writes and completion."""

from __future__ import annotations

import copy
import hashlib
import json
import shlex
import sqlite3
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from . import legacy
from .assurance import evidence_matrix
from .config import WorkflowConfig
from .context import EVIDENCE_PREFIX, freeze_external_evidence
from .decisions import TypeSafeRoutingObserver
from .delivery import export_handoff, gates, ready
from .discussion import DiscussionService
from .evidence import (
    apply_changes,
    capture_snapshot,
    merge_snapshots,
    prepare_snapshot_view,
    read_snapshot_files,
    snapshot_diff,
)
from .guardrails import (
    PLANNING_RULES,
    dependency_manifest,
    inspect_plan,
    revision_changes,
    task_contract,
    undeclared_dependencies,
)
from .performance import (
    check_batches,
    environment_identity,
    planning_recommendation,
    semantic_payload,
)
from .persistence import RunStore
from .planning import (
    can_synthesize,
    normalize_plan_checks,
    render_plan_handoff,
    required_objections,
    validate_plan_responses,
)
from .policy import choose_route
from .progress import render_card
from .proposals import IMPLEMENTATION_INSTRUCTIONS, expand_changes
from .review_context import build_review_context
from .reviews import instructions_for, validate_review
from .runtime import WorkerRuntime
from .sizing import plan_delta, size_tasks
from .storage import CheckpointSerializer
from .tracker import ready_tasks, validate_path, validate_tasks

SCHEMA_VERSION = 1
COORDINATOR_VERSION = "devloop-v2-1"


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def coordinator_fingerprint() -> str:
    """Freeze executable package sources so a saved run cannot silently change code."""
    return digest(
        {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(__file__).parent.glob("*.py"))
        }
    )


class GraphState(TypedDict):
    run: dict


class Coordinator:
    """One writer and a durable task DAG, with replay-safe model and file effects.

    Caller must hold the run lease while invoking or resuming the graph.
    Worker output is never interpreted as approval, a command, or a test result.
    """

    def __init__(
        self,
        root: Path,
        store: RunStore,
        *,
        config=None,
        runtime=None,
        backend="codex",
        runner=None,
        decision_service=None,
    ):
        self.root = Path(root).resolve()
        self.store = store
        if store.directory.resolve().is_relative_to(self.root):
            raise ValueError("Run artifacts must be outside the target project")
        self.config = config or WorkflowConfig()
        self.runtime = runtime
        self.backend = backend
        self.runner = runner or legacy.run_process
        self.decision_service = decision_service
        if self.decision_service is None and self.config.decision_mode == "shadow":
            self.decision_service = TypeSafeRoutingObserver()
        self.lock = threading.RLock()
        self.view_cache = {}
        self.performance = {"view_seconds": 0.0, "view_requests": 0, "view_reuses": 0}
        self.connection = sqlite3.connect(
            store.directory / "graph.sqlite", check_same_thread=False
        )
        builder = StateGraph(GraphState)
        names = [
            "baseline",
            "discussion",
            "clarification",
            "plan",
            "approval",
            "select",
            "implement",
            "verify",
            "diagnose",
            "task_done",
            "final_verify",
            "manual",
            "delivery",
            "pause_item",
            "developer",
            "complete",
        ]
        for name in names:
            builder.add_node(name, self._wrap(name))
        builder.add_edge(START, "baseline")
        routes = {name: name for name in names} | {"end": END}
        for name in names:
            builder.add_conditional_edges(
                name, lambda state: state["run"]["next"], routes
            )
        self.graph = builder.compile(
            checkpointer=SqliteSaver(self.connection, serde=CheckpointSerializer(store))
        )

    def _capture(self, root):
        started = time.perf_counter()
        try:
            snapshot = capture_snapshot(root)
            self.performance["snapshot_bytes_hashed"] = self.performance.get(
                "snapshot_bytes_hashed", 0
            ) + sum(f["size"] for f in snapshot["files"].values())
            return snapshot
        finally:
            self.performance["snapshot_seconds"] = (
                self.performance.get("snapshot_seconds", 0.0)
                + time.perf_counter()
                - started
            )
            self.performance["snapshot_requests"] = (
                self.performance.get("snapshot_requests", 0) + 1
            )

    def close(self):
        self.connection.close()

    def extend_repair_budget(self, path):
        """Apply an explicit bounded operator extension at a blocked human gate.

        Caller holds both leases. An exact manifest permits the source migration
        needed to install this recovery, never arbitrary workspace drift. Approval,
        spent calls, repairs, task evidence and unresolved blockers remain intact.
        """
        raw = Path(path).read_bytes()
        manifest = json.loads(raw)
        fields = {
            "run_id", "candidate_id", "plan_digest", "previous_fingerprint",
            "expected_limit", "expected_spent", "extra_repairs", "reason",
            "source_hashes", "workspace_updates",
        }
        diagnosis_fields = {
            "extra_diagnoses", "expected_diagnosis_limit", "expected_diagnosis_spent",
        }
        if not isinstance(manifest, dict) or set(manifest) not in (fields, fields | diagnosis_fields):
            raise ValueError("Repair extension requires an exact audited manifest")
        extra = manifest["extra_repairs"]
        extra_diagnoses = manifest.get("extra_diagnoses", 0)
        if (
            type(extra) is not int or not 0 <= extra <= 20
            or type(extra_diagnoses) is not int or not 0 <= extra_diagnoses <= 20
            or extra + extra_diagnoses == 0
            or (diagnosis_fields <= set(manifest) and (
                extra_diagnoses == 0
                or type(manifest["expected_diagnosis_limit"]) is not int
                or type(manifest["expected_diagnosis_spent"]) is not int
            ))
            or not isinstance(manifest["reason"], str)
            or not manifest["reason"].strip()
            or type(manifest["expected_limit"]) is not int
            or type(manifest["expected_spent"]) is not int
        ):
            raise ValueError("Budget extension requires a reason and 1..20 extra calls or repairs")
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        checkpoint = self.graph.get_state(config)
        previous = checkpoint.values.get("run", {})
        if (
            checkpoint.next != ("developer",)
            or run.get("next") != "developer"
            or run.get("resume_to") != "diagnose"
            or run.get("drift")
            or not run.get("approval")
            or run["approval"]["plan_digest"] != run["plan_digest"]
            or manifest["run_id"] != run["run_id"]
            or manifest["candidate_id"] != run["candidate"]["id"]
            or manifest["plan_digest"] != run["plan_digest"]
            or manifest["previous_fingerprint"] != run["coordinator_fingerprint"]
            or manifest["expected_limit"] != self.config.max_repairs
            or manifest["expected_spent"] != run["repair_count"]
            or (extra > 0 and run["repair_count"] < self.config.max_repairs)
            or (extra_diagnoses > 0 and (
                manifest["expected_diagnosis_limit"] != self.config.diagnosis_call_limit
                or manifest["expected_diagnosis_spent"] != run["diagnosis_calls"]
                or run["diagnosis_calls"] < self.config.diagnosis_call_limit
            ))
        ):
            raise ValueError("Repair extension requires the exact exhausted approved developer gate")
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or value.get("backend") != self.backend
                or value.get("workflow") != self.config.to_dict()
            ):
                raise ValueError("Repair extension cannot change run identity or frozen settings")
        for key in (
            "candidate", "current_task", "tasks", "approval", "plan_digest",
            "architecture_plan", "verification", "external_evidence",
            "baseline_results", "repair_count", "worker_jobs", "worker_calls",
            "planning_calls", "diagnosis_calls", "coordinator_fingerprint",
        ):
            if run.get(key) != previous.get(key):
                raise ValueError(f"Repair extension checkpoint differs: {key}")
        if any(job.get("status") not in {"completed", "rejected"}
               or (job.get("status") == "rejected" and job.get("provider_accepted") is not False)
               for job in run["worker_jobs"].values()):
            raise ValueError("Repair extension cannot bypass uncertain worker receipts")
        with self.store._connect() as db:
            if db.execute("SELECT EXISTS(SELECT 1 FROM effects WHERE receipt IS NULL)").fetchone()[0]:
                raise ValueError("Repair extension cannot bypass pending file effects")
        before_sources = manifest["source_hashes"]
        current_sources = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(Path(__file__).parent.glob("*.py"))
        }
        if (
            not isinstance(before_sources, dict)
            or set(before_sources) != set(current_sources)
            or digest(before_sources) != run["coordinator_fingerprint"]
            or any(before_sources[name] != current_sources[name]
                   for name in current_sources
                   if name not in {"graph.py", "config.py", "cli.py", "review_context.py"})
        ):
            raise ValueError("Repair extension source migration does not match the frozen package")
        updates = manifest["workspace_updates"]
        allowed = {
            "architech_pipeline/graph.py", "architech_pipeline/config.py",
            "architech_pipeline/cli.py", "architech_pipeline/review_context.py",
            "tests/test_runtime_v2.py", "tests/test_evaluation_normalization.py",
            "tests/test_repair_extension.py",
        }
        current = self._capture(self.root)
        changed = set(snapshot_diff(run["candidate"], current))
        if not isinstance(updates, dict) or set(updates) != changed or changed - allowed:
            raise ValueError("Repair extension cannot accept unlisted workspace drift")
        for relative, update in updates.items():
            if update != {
                "before": run["candidate"]["files"].get(relative),
                "after": current["files"].get(relative),
            }:
                raise ValueError("Repair extension workspace hashes do not match")
        probe = copy.deepcopy(run)
        probe["candidate"] = current
        if not self._fresh(probe):
            raise ValueError("Repair extension cannot bypass changed external or review evidence")
        updated = replace(
            self.config, max_repairs=self.config.max_repairs + extra,
            diagnosis_call_limit=self.config.diagnosis_call_limit + extra_diagnoses,
        )
        authorization = {
            "reason": manifest["reason"], "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "previous_limit": self.config.max_repairs, "new_limit": updated.max_repairs,
            "spent_repairs": run["repair_count"],
            "previous_diagnosis_limit": self.config.diagnosis_call_limit,
            "new_diagnosis_limit": updated.diagnosis_call_limit,
            "spent_diagnoses": run["diagnosis_calls"],
            "previous_fingerprint": run["coordinator_fingerprint"],
            "new_fingerprint": coordinator_fingerprint(),
            "previous_candidate_id": run["candidate"]["id"],
            "new_candidate_id": current["id"], "workspace_updates": updates,
            "source": "operator_cli", "at": datetime.now(UTC).isoformat(),
        }
        run["history"].append({"repair_budget_extension": authorization})
        run.setdefault("operator_authorizations", []).append(authorization)
        if changed:
            for task in run["tasks"]:
                if task["status"] == "completed":
                    task["evidence_stale"] = True
            run["manual_results"] = []
            run.pop("verification_record", None)
            run.pop("review_recovery", None)
        run.update(
            candidate=current, workflow=updated.to_dict(),
            coordinator_fingerprint=coordinator_fingerprint(),
            pipeline_status="paused", next="diagnose",
            pause_reason="Audited budget allowance extended; original blocker requires diagnosis",
        )
        run.pop("pending", None)
        # Supersede only the blocked interrupt; diagnosis still owns repair routing.
        self.graph.update_state(config, {"run": run}, as_node="verify")
        self.store.save(run)
        self.config = updated

    def create(
        self,
        task: str,
        *,
        pause_after_item=False,
        publication=None,
        control_paths=(),
        evidence_manifest=None,
    ) -> dict:
        if not task.strip():
            raise ValueError("Task cannot be empty")
        snapshot = self._capture(self.root)
        run_id = str(uuid.uuid4())
        state = {
            "schema_version": SCHEMA_VERSION,
            "assurance_schema": 1,
            "coordinator_version": COORDINATOR_VERSION,
            "coordinator_fingerprint": coordinator_fingerprint(),
            "run_id": run_id,
            "root": str(self.root),
            "task": task,
            "pipeline_status": "planning",
            "next": "baseline",
            "tasks": [],
            "architecture_plan": "",
            "plan_revision": 0,
            "approval": None,
            "candidate": snapshot,
            "initial_candidate": snapshot,
            "verification": legacy.load_verification(self.root),
            "workflow": self.config.to_dict(),
            "planning_recommendation": planning_recommendation(task, snapshot),
            "backend": self.backend,
            "baseline_results": [],
            "verification_results": [],
            "manual_results": [],
            "manual_checks": [],
            "plan_checks": [],
            "baseline_policy": "require_clean",
            "repair_count": 0,
            "diagnosis_calls": 0,
            "planning_calls": 0,
            "worker_calls": 0,
            "worker_jobs": {},
            "telemetry": {"cache_hits": {}, "node_seconds": {}},
            "discussion_checkpoint": {},
            "discussion": {},
            "error_log": "",
            "decisions": [],
            "history": [],
            "pause_after_item": pause_after_item,
            "publication": publication,
            "allowed_control_paths": [validate_path(path) for path in control_paths],
            "external_evidence": freeze_external_evidence(evidence_manifest, self.store)
            if evidence_manifest
            else None,
            "budget_extensions": [],
            "resume_command": shlex.join(
                [
                    sys.executable,
                    "-m",
                    "architech_pipeline",
                    "--resume",
                    str(self.store.directory),
                ]
            ),
        }
        self.store.save(state)
        return state

    def invoke(self, state=None, *, response=None):
        run = state or self.store.load()
        if (
            run.get("schema_version") != SCHEMA_VERSION
            or run.get("coordinator_version") != COORDINATOR_VERSION
            or run.get("coordinator_fingerprint") != coordinator_fingerprint()
        ):
            raise ValueError(
                "Coordinator/checkpoint version mismatch; explicit migration required"
            )
        if run["root"] != str(self.root):
            raise ValueError("Resume root differs from checkpoint workspace")
        if run["workflow"] != self.config.to_dict() or run["backend"] != self.backend:
            raise ValueError("Resume must use the frozen workflow and backend")
        config = {
            "configurable": {"thread_id": run["run_id"]},
            "recursion_limit": 10000,
        }
        if state is not None:
            source = {"run": state}
        elif response is not None:
            source = Command(resume=response)
        else:
            snapshot = self.graph.get_state(config)
            if run.get("pipeline_status") == "awaiting_device":
                resumed = copy.deepcopy(snapshot.values["run"])
                resumed.update(next="final_verify", device_checks_deferred=False)
                self.graph.update_state(config, {"run": resumed}, as_node="select")
                snapshot = self.graph.get_state(config)
            gates = [item.value for task in snapshot.tasks for item in task.interrupts]
            if gates and gates[0].get("kind") == "manual":
                # A later return to a manual gate gets fresh automated evidence;
                # observations from the previous session must be reconfirmed.
                resumed = copy.deepcopy(snapshot.values["run"])
                resumed.update(manual_results=[], next="final_verify")
                self.graph.update_state(config, {"run": resumed}, as_node="select")
            source = None
        return self.graph.invoke(source, config)

    def refresh_planning(
        self,
        *,
        evidence_manifest=None,
        extra_planning_calls=0,
        extension_reason="",
        planning_review_mode=None,
    ):
        """Explicit migration of an untouched, initial planning failure only.

        Caller holds both leases. Preserve frozen inputs, receipts and budgets;
        a new planning generation revalidates evidence under the fixed code.
        Never migrate approved work, writes, or an uncertain provider operation.
        """
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        checkpoint = self.graph.get_state(config)
        previous = checkpoint.values.get("run", {})
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or WorkflowConfig(**value.get("workflow", {})).to_dict()
                != self.config.to_dict()
                or value.get("backend") != self.backend
                or value.get("approval")
                or value.get("tasks")
                or value.get("plan_revision", 0) != 0
                or value.get("repair_count", 0) != 0
                or value.get("next") not in {"discussion", "clarification", "plan"}
            ):
                raise ValueError(
                    "Planning refresh requires an untouched initial planning checkpoint"
                )
        recognized = []
        for key, job in run["worker_jobs"].items():
            rejected = run["discussion_checkpoint"].get("jobs", {}).get(key, {})
            error = rejected.get("error", "")
            if (
                job["status"] == "pending"
                and rejected.get("status") == "failed"
                and rejected.get("role") == job.get("role")
                and legacy.codex_input_rejection(error)
            ):
                job.update(
                    status="rejected",
                    provider_accepted=False,
                    failure_kind="input_too_large",
                    error="Recorded Codex turn/start input_too_large rejection",
                )
                recognized.append(
                    {
                        "worker": key,
                        "diagnostic_sha256": hashlib.sha256(error.encode()).hexdigest(),
                    }
                )
        if self.store.has_effects() or any(
            job["status"] != "completed"
            and not (
                job["status"] == "rejected" and job.get("provider_accepted") is False
            )
            for job in run["worker_jobs"].values()
        ):
            raise ValueError(
                "Planning refresh cannot bypass file effects or uncertain worker receipts"
            )
        if any(
            run[key] != previous.get(key)
            for key in (
                "run_id",
                "candidate",
                "baseline_results",
                "verification",
                "task",
            )
        ) or not self._fresh(run):
            raise ValueError(
                "Planning refresh requires unchanged frozen inputs and workspace"
            )
        if (
            type(extra_planning_calls) is not int
            or not 0 <= extra_planning_calls <= 100
        ):
            raise ValueError("Planning extension must be an integer from 0 to 100")
        if extra_planning_calls and (
            not isinstance(extension_reason, str) or not extension_reason.strip()
        ):
            raise ValueError("An explicit planning extension requires a reason")
        new_limit = self.config.planning_call_limit + extra_planning_calls
        if planning_review_mode not in {None, "full", "lean"}:
            raise ValueError("Planning review mode must be full or lean")
        selected_mode = planning_review_mode or self.config.critique_mode
        updated_config = replace(
            self.config,
            planning_call_limit=new_limit,
            critique_mode=selected_mode,
            critique_rounds=1 if planning_review_mode else self.config.critique_rounds,
        )
        used = run["planning_calls"] + run["discussion_checkpoint"].get("calls", 0)
        minimum = (
            1
            if self.config.profile != "review"
            else 5
            + (
                (1 if updated_config.critique_mode == "lean" else 4)
                if updated_config.critique_rounds
                else 0
            )
        )
        if new_limit - used < minimum:
            raise ValueError(
                "Insufficient planning budget for a fresh discussion and synthesis; explicitly extend planning calls"
            )
        external = (
            freeze_external_evidence(evidence_manifest, self.store)
            if evidence_manifest
            else run.get("external_evidence")
        )
        # Build and validate the combined view before changing a checkpoint.
        self._view(run["candidate"], external)
        if extra_planning_calls:
            run.setdefault("budget_extensions", []).append(
                {
                    "scope": "planning_call_limit",
                    "previous_limit": self.config.planning_call_limit,
                    "new_limit": new_limit,
                    "extra_calls": extra_planning_calls,
                    "consumed_before": used,
                    "reason": extension_reason.strip(),
                    "source": "operator_cli",
                }
            )
        if planning_review_mode:
            run["history"].append(
                {
                    "planning_review_change": {
                        "previous_mode": self.config.critique_mode,
                        "new_mode": updated_config.critique_mode,
                        "previous_critique_rounds": self.config.critique_rounds,
                        "new_critique_rounds": updated_config.critique_rounds,
                        "source": "operator_cli",
                    }
                }
            )
        run["workflow"] = updated_config.to_dict()
        run["external_evidence"] = external
        run["history"].append(
            {
                "planning_refresh": {
                    "previous_fingerprint": run.get("coordinator_fingerprint"),
                    "new_fingerprint": coordinator_fingerprint(),
                    "worker_calls_preserved": run["worker_calls"],
                    "discussion_calls_preserved": run["discussion_checkpoint"].get(
                        "calls", 0
                    ),
                    "recognized_input_rejections": recognized,
                }
            }
        )
        run["planning_refresh_generation"] = (
            run.get("planning_refresh_generation", 0) + 1
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            pipeline_status="planning",
            next="discussion" if self.config.profile == "review" else "plan",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="baseline")
        self.store.save(run)
        self.config = updated_config

    def prepare_synthesis(self):
        """Resume an untouched planning run directly from validated saved reviews.

        This spends only the reserved synthesis call; it neither resolves dissent
        nor approves a plan. Caller holds workspace and run leases.
        """
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        previous = self.graph.get_state(config).values.get("run", {})
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or WorkflowConfig(**value.get("workflow", {})).to_dict()
                != self.config.to_dict()
                or value.get("backend") != self.backend
                or value.get("approval")
                or value.get("tasks")
                or value.get("plan_revision", 0)
                or value.get("repair_count", 0)
                or value.get("next") not in {"discussion", "clarification", "plan"}
            ):
                raise ValueError(
                    "Direct synthesis requires an untouched initial planning checkpoint"
                )
        if self.store.has_effects() or any(
            job["status"] != "completed"
            and not (
                job["status"] == "rejected" and job.get("provider_accepted") is False
            )
            for job in run["worker_jobs"].values()
        ):
            raise ValueError(
                "Direct synthesis cannot bypass effects or uncertain worker receipts"
            )
        if any(
            run[key] != previous.get(key)
            for key in (
                "run_id",
                "candidate",
                "baseline_results",
                "verification",
                "task",
                "external_evidence",
            )
        ) or not self._fresh(run):
            raise ValueError("Direct synthesis requires unchanged frozen inputs")
        if not can_synthesize(
            run.get("discussion", {}), self.config, self._context(run)
        ):
            raise ValueError(
                "Direct synthesis requires complete valid saved assessments and critique"
            )
        used = run["planning_calls"] + run["discussion_checkpoint"].get("calls", 0)
        if used >= self.config.planning_call_limit:
            raise ValueError(
                "No reserved synthesis call remains; no budget reset permitted"
            )
        run["history"].append(
            {
                "direct_synthesis": {
                    "previous_fingerprint": run.get("coordinator_fingerprint"),
                    "new_fingerprint": coordinator_fingerprint(),
                    "consumed_before": used,
                    "objection_keys": [
                        item["key"] for item in required_objections(run["discussion"])
                    ],
                    "source": "operator_cli",
                }
            }
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            next="plan",
            pipeline_status="planning",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="discussion")
        self.store.save(run)

    def prepare_plan_proposal(self, path):
        """Import an audited, unapproved operator proposal using a saved response.

        This repairs/repackages a draft without fabricating another model receipt
        or resetting spent calls. The original model output stays immutable.
        """
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        previous = self.graph.get_state(config).values.get("run", {})
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or value.get("backend") != self.backend
                or WorkflowConfig(**value.get("workflow", {})).to_dict()
                != self.config.to_dict()
                or value.get("approval")
                or value.get("tasks")
                or value.get("plan_revision", 0)
                or value.get("repair_count", 0)
            ):
                raise ValueError(
                    "Proposal import requires an untouched unapproved planning checkpoint"
                )
        if self.store.has_effects() or not self._fresh(run):
            raise ValueError(
                "Proposal import cannot bypass file effects or workspace drift"
            )
        if any(
            job["status"] != "completed"
            and not (
                job["status"] == "rejected" and job.get("provider_accepted") is False
            )
            for job in run["worker_jobs"].values()
        ):
            raise ValueError("Proposal import cannot bypass uncertain worker receipts")
        if any(
            run[key] != previous.get(key)
            for key in (
                "run_id",
                "candidate",
                "baseline_results",
                "verification",
                "task",
                "external_evidence",
            )
        ):
            raise ValueError("Proposal import requires unchanged frozen inputs")
        candidates = [
            key
            for key in run.get("planning_call_reservations", {})
            if run["worker_jobs"].get(key, {}).get("status") == "completed"
        ]
        if not candidates:
            raise ValueError(
                "Proposal import requires a completed saved synthesis response"
            )
        source = candidates[-1]
        raw = Path(path).read_bytes()
        proposal = json.loads(raw)
        if (
            set(proposal) != {"source_receipt", "reason", "proposal"}
            or proposal["source_receipt"] != source
            or not isinstance(proposal["reason"], str)
            or not proposal["reason"].strip()
        ):
            raise ValueError(
                "Operator proposal requires its exact saved receipt and a reason"
            )
        normalized = normalize_plan_checks(proposal["proposal"])
        tasks = validate_tasks(normalized.get("tasks"))
        validate_plan_responses(
            normalized, run["discussion"], tasks, self._context(run)
        )
        receipt_hash = digest(run["worker_jobs"][source]["result"])
        run["plan_proposal_override"] = {
            "source_receipt": source,
            "source_result_digest": receipt_hash,
            "proposal_digest": digest(normalized),
            "proposal": normalized,
            "reason": proposal["reason"],
            "origin": "operator_proposal",
            "artifact_sha256": hashlib.sha256(raw).hexdigest(),
        }
        run["history"].append(
            {
                "unapproved_plan_proposal": {
                    key: value
                    for key, value in run["plan_proposal_override"].items()
                    if key != "proposal"
                }
            }
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            next="plan",
            pipeline_status="planning",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="discussion")
        self.store.save(run)

    def prepare_review_recovery(self, path):
        """Audit legacy severity explicitly; preserve approval, effects and budgets.

        Caller holds both leases. No implementation or provider is invoked. Missing
        historical command output is re-measured, never reconstructed as a past pass.
        """
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        checkpoint = self.graph.get_state(config)
        previous = checkpoint.values.get("run", {})
        raw = Path(path).read_bytes()
        manifest = json.loads(raw)
        if (
            set(manifest)
            != {
                "reason",
                "previous_fingerprint",
                "candidate_id",
                "task_id",
                "plan_digest",
                "reviews",
            }
            or not isinstance(manifest["reason"], str)
            or not manifest["reason"].strip()
        ):
            raise ValueError(
                "Review recovery requires an exact audited manifest and reason"
            )
        if (
            run.get("pipeline_status") != "blocked"
            or run.get("next") != "verify"
            or not run.get("approval")
            or checkpoint.next != ("verify",)
            or manifest["previous_fingerprint"] != run.get("coordinator_fingerprint")
            or manifest["candidate_id"] != run["candidate"]["id"]
            or manifest["task_id"] != run["current_task"]
            or manifest["plan_digest"] != run["plan_digest"]
            or run["approval"]["plan_digest"] != run["plan_digest"]
        ):
            raise ValueError(
                "Review recovery requires the exact approved blocked verification checkpoint"
            )
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or value.get("backend") != self.backend
                or value.get("workflow") != self.config.to_dict()
            ):
                raise ValueError(
                    "Review recovery cannot change run identity or workflow"
                )
        for key in (
            "candidate",
            "current_task",
            "tasks",
            "approval",
            "plan_digest",
            "architecture_plan",
            "verification",
            "external_evidence",
            "baseline_results",
            "repair_count",
        ):
            if run[key] != previous.get(key):
                raise ValueError(f"Review recovery frozen inputs differ: {key}")
        if not self._fresh(run):
            raise ValueError("Review recovery cannot bypass candidate drift")
        if any(
            job["status"] != "completed"
            and not (
                job["status"] == "rejected" and job.get("provider_accepted") is False
            )
            for job in run["worker_jobs"].values()
        ):
            raise ValueError("Review recovery cannot bypass uncertain worker receipts")
        with self.store._connect() as db:
            if db.execute(
                "SELECT EXISTS(SELECT 1 FROM effects WHERE receipt IS NULL)"
            ).fetchone()[0]:
                raise ValueError("Review recovery cannot bypass pending file effects")
        rows = manifest["reviews"]
        if not isinstance(rows, dict) or set(rows) != {
            "code_reviewer",
            "acceptance_reviewer",
        }:
            raise ValueError(
                "Review recovery requires exactly two audited reviewer receipts"
            )
        context = self._context(run)
        context["baseline_results"] = context["baseline_results"] + self._all_checks(
            run, self._task(run)
        )
        for role, row in rows.items():
            if not isinstance(row, dict) or set(row) != {
                "receipt",
                "result_digest",
                "blocking",
            }:
                raise ValueError(
                    "Recovery row requires receipt, result_digest and explicit blocking flags"
                )
            job = run["worker_jobs"].get(row["receipt"], {})
            value = copy.deepcopy(job.get("result"))
            if (
                job.get("status") != "completed"
                or job.get("role") != role
                or digest(value) != row["result_digest"]
                or not isinstance(value, dict)
                or not isinstance(value.get("findings"), list)
                or not isinstance(row["blocking"], list)
                or len(row["blocking"]) != len(value["findings"])
                or any(type(flag) is not bool for flag in row["blocking"])
            ):
                raise ValueError(
                    "Legacy receipt or explicit severity classification is invalid"
                )
            for finding, flag in zip(value["findings"], row["blocking"], strict=True):
                if not isinstance(finding, dict) or "blocking" in finding:
                    raise ValueError("Recovery classifies legacy findings only")
                finding["blocking"] = flag
            validate_review(value, context)
        binding = self._verification_binding(run)
        record = run.get("verification_record", {})
        if record.get("binding") != binding or record.get("results_digest") != digest(
            run["verification_results"]
        ):
            results = self._checks(run, self._all_checks(run, self._task(run)))
            if not self._fresh(run):
                raise ValueError("Candidate changed during recovery checks")
            run["verification_results"] = results
            run["verification_record"] = {
                "binding": binding,
                "results_digest": digest(results),
                "pending_review": True,
            }
        run["review_recovery"] = {"binding": binding, "reviews": rows}
        run["history"].append(
            {
                "review_contract_recovery": {
                    "reason": manifest["reason"],
                    "previous_fingerprint": manifest["previous_fingerprint"],
                    "new_fingerprint": coordinator_fingerprint(),
                    "artifact_sha256": hashlib.sha256(raw).hexdigest(),
                    "reviews": rows,
                    "binding": binding,
                    "verification_note": "Freshly measured if original command output was not durably saved; no historical outputs fabricated",
                }
            }
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            pipeline_status="paused",
            error_log="",
            pause_reason="Review contract migrated; resume verification using audited cached receipts",
            next="verify",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="implement")
        self.store.save(run)

    def prepare_implementation_recovery(self, path):
        """Migrate an exact empty-response failure to compact output; no dispatch."""
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        checkpoint = self.graph.get_state(config)
        previous = checkpoint.values.get("run", {})
        raw = Path(path).read_bytes()
        manifest = json.loads(raw)
        if (
            not isinstance(manifest, dict)
            or set(manifest)
            != {"receipt", "result_digest", "previous_fingerprint", "reason"}
            or not isinstance(manifest["reason"], str)
            or not manifest["reason"].strip()
        ):
            raise ValueError(
                "Implementation recovery requires an exact receipt manifest and reason"
            )
        if (
            run.get("pipeline_status") != "blocked"
            or run.get("next") != "implement"
            or run.get("error_log")
            != "ValueError: Implementation returned no file changes"
            or checkpoint.next != ("implement",)
            or not run.get("approval")
            or run["approval"]["plan_digest"] != run["plan_digest"]
            or manifest["previous_fingerprint"] != run.get("coordinator_fingerprint")
        ):
            raise ValueError(
                "Recovery requires the approved empty-response implementation checkpoint"
            )
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or value.get("backend") != self.backend
                or value.get("workflow") != self.config.to_dict()
            ):
                raise ValueError("Recovery cannot change run identity or workflow")
        for key in (
            "candidate",
            "current_task",
            "approval",
            "plan_digest",
            "architecture_plan",
            "verification",
            "external_evidence",
            "baseline_results",
            "repair_count",
            "plan_revision",
        ):
            if run[key] != previous.get(key):
                raise ValueError(f"Recovery frozen inputs differ: {key}")
        prior_tasks = copy.deepcopy(previous["tasks"])
        for task in prior_tasks:
            if task["id"] == run["current_task"] and task["status"] == "ready":
                task["status"] = "running"
        if prior_tasks != run["tasks"] or not self._fresh(run):
            raise ValueError("Recovery cannot bypass task changes or candidate drift")
        task = self._task(run)
        operation = (
            f"{run['run_id']}/{run['plan_revision']}/{task['id']}/{task['attempts']}"
        )
        job = run["worker_jobs"].get(manifest["receipt"], {})
        if (
            job.get("status") != "completed"
            or job.get("role") != task["specialist"]
            or job.get("operation_id") != operation
            or job.get("result", {}).get("changes") != []
            or digest(job.get("result")) != manifest["result_digest"]
            or self.store.get_effect(operation) is not None
            or operation in run.get("implementation_proposals", {})
        ):
            raise ValueError(
                "Recovery requires an unchanged empty receipt with no implementation effects"
            )
        if any(
            j["status"] != "completed"
            and not (j["status"] == "rejected" and j.get("provider_accepted") is False)
            for j in run["worker_jobs"].values()
        ):
            raise ValueError("Recovery cannot bypass uncertain worker calls")
        with self.store._connect() as db:
            if db.execute(
                "SELECT EXISTS(SELECT 1 FROM effects WHERE receipt IS NULL)"
            ).fetchone()[0]:
                raise ValueError("Recovery cannot bypass pending file effects")
        run["implementation_return_recovery"] = manifest | {"operation": operation}
        run["history"].append(
            {
                "implementation_return_recovery": manifest
                | {
                    "operation": operation,
                    "new_fingerprint": coordinator_fingerprint(),
                    "artifact_sha256": hashlib.sha256(raw).hexdigest(),
                    "worker_calls_preserved": run["worker_calls"],
                    "repair_count_preserved": run["repair_count"],
                }
            }
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            pipeline_status="paused",
            error_log="",
            next="implement",
            pause_reason="Compact implementation return prepared; next worker call remains counted",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="select")
        self.store.save(run)

    def prepare_review_context_refresh(self, path):
        """Keep passing evidence and explicit blockers; re-review only failed roles."""
        run = self.store.load()
        config = {"configurable": {"thread_id": run["run_id"]}}
        checkpoint = self.graph.get_state(config)
        previous = checkpoint.values.get("run", {})
        raw = Path(path).read_bytes()
        manifest = json.loads(raw)
        if (
            not isinstance(manifest, dict)
            or set(manifest) != {"previous_fingerprint", "reason", "reviews"}
            or not isinstance(manifest["reason"], str)
            or not manifest["reason"].strip()
            or manifest["previous_fingerprint"] != run.get("coordinator_fingerprint")
            or run.get("pipeline_status") != "blocked"
            or run.get("next") != "verify"
            or checkpoint.next != ("verify",)
            or not run.get("approval")
            or run["approval"]["plan_digest"] != run["plan_digest"]
        ):
            raise ValueError(
                "Review context refresh requires an exact approved blocked review checkpoint"
            )
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or value.get("backend") != self.backend
                or value.get("workflow") != self.config.to_dict()
            ):
                raise ValueError(
                    "Review refresh cannot change run identity or workflow"
                )
        for key in (
            "candidate",
            "tasks",
            "current_task",
            "approval",
            "plan_digest",
            "architecture_plan",
            "verification",
            "external_evidence",
            "baseline_results",
            "repair_count",
        ):
            if run[key] != previous.get(key):
                raise ValueError(f"Review refresh frozen inputs differ: {key}")
        if not self._fresh(run):
            raise ValueError("Review refresh cannot bypass candidate drift")
        if any(
            j["status"] != "completed"
            and not (j["status"] == "rejected" and j.get("provider_accepted") is False)
            for j in run["worker_jobs"].values()
        ):
            raise ValueError("Review refresh cannot bypass uncertain worker calls")
        with self.store._connect() as db:
            if db.execute(
                "SELECT EXISTS(SELECT 1 FROM effects WHERE receipt IS NULL)"
            ).fetchone()[0]:
                raise ValueError("Review refresh cannot bypass pending file effects")
        binding = self._verification_binding(run)
        record = run.get("verification_record", {})
        if (
            record.get("pending_review") is not True
            or record.get("binding") != binding
            or record.get("results_digest") != digest(run["verification_results"])
        ):
            raise ValueError(
                "Review refresh requires durable verification for the unchanged candidate"
            )
        rows = manifest["reviews"]
        if not isinstance(rows, dict) or set(rows) != {
            "code_reviewer",
            "acceptance_reviewer",
        }:
            raise ValueError(
                "Review refresh requires both exact completed reviewer receipts"
            )
        context = self._context(run)
        context["baseline_results"] = (
            context["baseline_results"] + run["verification_results"]
        )
        blocked = False
        for role, row in rows.items():
            if not isinstance(row, dict) or set(row) != {"receipt", "result_digest"}:
                raise ValueError("Review refresh requires receipt and result_digest")
            job = run["worker_jobs"].get(row["receipt"], {})
            if (
                job.get("status") != "completed"
                or job.get("role") != role
                or digest(job.get("result")) != row["result_digest"]
            ):
                raise ValueError("Review refresh receipt changed")
            value = validate_review(job["result"], context)
            blocked |= not value["passed"]
        if not blocked:
            raise ValueError("Review refresh requires an unresolved blocking review")
        run["review_packet"] = build_review_context(self.store, run)
        run["review_context_refresh"] = {"binding": binding, "reviews": rows}
        run["history"].append(
            {
                "review_context_refresh": manifest
                | {
                    "new_fingerprint": coordinator_fingerprint(),
                    "artifact_sha256": hashlib.sha256(raw).hexdigest(),
                    "packet_id": run["review_packet"]["snapshot"]["id"],
                    "binding": binding,
                }
            }
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            pipeline_status="paused",
            next="verify",
            error_log="",
            pause_reason="Review evidence refreshed; blockers retained for reassessment without implementation repair",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="implement")
        self.store.save(run)

    def prepare_handoff_upgrade(self):
        """Explicit migration only after all implementation and automated review passed."""
        run = self.store.load()
        ready(run)
        config = {"configurable": {"thread_id": run["run_id"]}}
        previous = self.graph.get_state(config).values.get("run", {})
        if run.get("pipeline_status") not in {
            "completed",
            "awaiting_manual",
            "awaiting_device",
            "paused",
        } or run.get("next") not in {"manual", "end", "delivery"}:
            raise ValueError("Handoff upgrade requires a post-verification checkpoint")
        for value in (run, previous):
            if (
                value.get("schema_version") != SCHEMA_VERSION
                or value.get("coordinator_version") != COORDINATOR_VERSION
                or value.get("root") != str(self.root)
                or value.get("backend") != self.backend
                or WorkflowConfig(**value.get("workflow", {})).to_dict()
                != self.config.to_dict()
            ):
                raise ValueError(
                    "Handoff upgrade cannot change execution settings or identity"
                )
        for key in (
            "candidate",
            "tasks",
            "approval",
            "plan_digest",
            "architecture_plan",
            "verification",
            "external_evidence",
            "baseline_results",
            "verification_results",
            "reviews",
            "manual_results",
            "manual_checks",
            "repair_count",
        ):
            if run[key] != previous.get(key):
                raise ValueError(f"Handoff upgrade checkpoint differs: {key}")
        if not self._fresh(run):
            raise ValueError("Handoff upgrade cannot bypass source/evidence drift")
        if any(
            j["status"] != "completed"
            and not (j["status"] == "rejected" and j.get("provider_accepted") is False)
            for j in run["worker_jobs"].values()
        ):
            raise ValueError("Handoff upgrade cannot bypass uncertain worker calls")
        with self.store._connect() as db:
            if db.execute(
                "SELECT EXISTS(SELECT 1 FROM effects WHERE receipt IS NULL)"
            ).fetchone()[0]:
                raise ValueError("Handoff upgrade cannot bypass pending file effects")
        run["history"].append(
            {
                "verified_handoff_upgrade": {
                    "previous_fingerprint": run["coordinator_fingerprint"],
                    "new_fingerprint": coordinator_fingerprint(),
                    "previous_workflow": run["workflow"],
                    "reason": "Explicit operator migration of reporting/manual/handoff phase; no implementation, evidence, approval or budget reset",
                }
            }
        )
        run.update(
            coordinator_fingerprint=coordinator_fingerprint(),
            workflow=self.config.to_dict(),
            assurance_schema=1,
            next="delivery",
            pipeline_status="paused",
        )
        run.pop("pending", None)
        self.graph.update_state(config, {"run": run}, as_node="final_verify")
        self.store.save(run)

    def _wrap(self, name):
        def node(state):
            started = time.perf_counter()
            self.view_cache.clear()
            run = copy.deepcopy(state["run"])
            # Durable worker receipts may be ahead of the last graph checkpoint
            # if the process died after a provider response but before node return.
            latest = self.store.load()
            for key in (
                "worker_jobs",
                "worker_calls",
                "discussion_checkpoint",
                "planning_calls",
                "planning_call_reservations",
                "verification_results",
                "verification_record",
                "implementation_proposals",
                "telemetry",
                "artifact_jobs",
            ):
                if key in latest:
                    run[key] = copy.deepcopy(latest[key])
            legacy.log(
                name,
                f"Run {run['run_id']} · {sum(t['status'] == 'completed' for t in run['tasks'])}/{len(run['tasks'])} work items completed",
            )
            try:
                getattr(self, f"node_{name}")(run)
            except BaseException:
                latest = self.store.load()
                measured = latest.setdefault("telemetry", {}).setdefault(
                    "node_seconds", {}
                )
                measured[name] = measured.get(name, 0.0) + time.perf_counter() - started
                latest.setdefault("telemetry", {})["local_io"] = {
                    **self.performance,
                    **self.store.metrics,
                }
                self.store.save(latest)
                if name in {
                    "approval",
                    "clarification",
                    "developer",
                    "manual",
                    "pause_item",
                }:
                    print(render_card(latest, event=name), flush=True)
                raise
            measured = run.setdefault("telemetry", {}).setdefault("node_seconds", {})
            measured[name] = measured.get(name, 0.0) + time.perf_counter() - started
            run["telemetry"]["local_io"] = {**self.performance, **self.store.metrics}
            self.store.save(run)
            if name in {"plan", "task_done", "diagnose", "delivery", "complete"}:
                print(render_card(run, event=name), flush=True)
            return {"run": run}

        return node

    def _view(self, snapshot, external=None, review_packet=None, artifacts=()):
        started = time.perf_counter()
        self.performance["view_requests"] += 1
        extras = (
            [(Path(external["directory"]), external["snapshot"])] if external else []
        )
        if review_packet:
            extras.append((Path(review_packet["directory"]), review_packet["snapshot"]))
        extras.extend((Path(p["directory"]), p["snapshot"]) for p in artifacts)
        combined = merge_snapshots(snapshot, *(item[1] for item in extras))
        directory = self.store.directory / "views" / ("full-" + combined["id"])
        # Parallel workers share a single atomically built, complete view.
        with self.lock:
            cached = self.view_cache.get(combined["id"])
            if cached:
                # Reuse decoded contents/catalog, never stale hash verification.
                if directory.is_symlink() or self._capture(directory) != combined:
                    raise ValueError("Frozen evidence view is incomplete or changed")
                for source, expected in [(self.root, snapshot), *extras]:
                    if self._capture(Path(source)) != expected:
                        raise ValueError("Candidate drift before evidence view reuse")
                files, catalog = copy.deepcopy(cached)
                self.performance["view_reuses"] += 1
            else:
                catalog = prepare_snapshot_view(
                    self.root, snapshot, directory, extras=extras
                )
                files = (
                    {}
                    if self.backend == "codex"
                    else read_snapshot_files(directory, combined)
                )
            if external:
                for name, origin in external["provenance"].items():
                    catalog[name]["provenance"] = origin
            self.view_cache[combined["id"]] = copy.deepcopy((files, catalog))
        self.performance["view_seconds"] += time.perf_counter() - started
        return directory, files, catalog

    def _worker(self, run, role, instructions, payload):
        # Evidence failures are preflight failures, not dispatched worker calls.
        view, _, _ = self._view(
            run["candidate"],
            run.get("external_evidence"),
            run.get("review_packet"),
            run.get("artifact_packets", []),
        )
        request = {"role": role, "instructions": instructions, "payload": payload}
        exact_key = digest(request)
        semantic_key = digest(
            {
                **request,
                "payload": semantic_payload(payload),
                "environment": environment_identity(),
            }
        )
        key = exact_key
        with self.lock:
            old = run["worker_jobs"].get(key)
            if old and old.get("environment") not in (None, environment_identity()):
                raise RuntimeError(
                    "Worker environment changed; restore it or reconcile the saved receipt explicitly"
                )
            if not old and role in {"code_reviewer", "acceptance_reviewer"}:
                old = next(
                    (
                        job
                        for job in run["worker_jobs"].values()
                        if job.get("semantic_digest") == semantic_key
                    ),
                    None,
                )
            if old and old["status"] == "completed":
                hits = run.setdefault("telemetry", {}).setdefault("cache_hits", {})
                phase = run.get("next", "unknown")
                hits[phase] = hits.get(phase, 0) + 1
                self.store.save(run, export=False)
                return copy.deepcopy(old["result"])
            if old:
                # An uncertain model call is read-only but may have consumed usage.
                # Retrying is explicit, and still consumes the original run budget.
                raise RuntimeError(
                    f"Uncertain worker operation {key}; inspect the run report before an explicit retry"
                )
            maximum = (
                self.config.planning_call_limit
                + 5 * max(1, len(run["tasks"]))
                + 4 * self.config.max_repairs
                + self.config.diagnosis_call_limit
                + 10
            )
            if run["worker_calls"] >= maximum:
                raise RuntimeError("Global worker-call budget exhausted")
            run["worker_calls"] += 1
            run["worker_jobs"][key] = {
                "role": role,
                "status": "pending",
                "input_digest": key,
                "semantic_digest": semantic_key,
                "request_digest": exact_key,
                "request_bytes": len(json.dumps(request, ensure_ascii=False).encode()),
                "environment": environment_identity(),
                "operation_id": run.get("active_operation"),
                "phase": run.get("next", "unknown"),
                "started_at": datetime.now(UTC).isoformat(),
            }
            self.store.save(run, export=False)
        runtime = self.runtime or WorkerRuntime(view, self.backend, config=self.config)
        started = time.perf_counter()
        try:
            result = runtime.run(role, instructions, copy.deepcopy(payload))
        except legacy.CodexInputRejected as exc:
            with self.lock:
                run["worker_jobs"][key].update(
                    status="rejected",
                    provider_accepted=False,
                    error=str(exc),
                    failure_kind="input_too_large",
                    elapsed_seconds=time.perf_counter() - started,
                )
                self.store.save(run, export=False)
            raise
        except Exception as exc:
            with self.lock:
                run["worker_jobs"][key].update(
                    error=f"{type(exc).__name__}: {exc}",
                    elapsed_seconds=time.perf_counter() - started,
                )
                self.store.save(run, export=False)
            raise
        if not isinstance(result, dict):
            raise TypeError("Worker must return an object")
        with self.lock:
            run["worker_jobs"][key].update(
                status="completed",
                result=result,
                elapsed_seconds=time.perf_counter() - started,
                serialized_result_bytes=len(
                    json.dumps(result, ensure_ascii=False).encode("utf-8")
                ),
            )
            self.store.save(run, export=False)
        return copy.deepcopy(result)

    def _context(self, run):
        _, files, catalog = self._view(
            run["candidate"],
            run.get("external_evidence"),
            run.get("review_packet"),
            run.get("artifact_packets", []),
        )
        if self.backend == "codex":
            # Codex reads the complete frozen tree. Do not duplicate megabytes
            # of source in every independent assessment, critique and review.
            files = {}
        for name, entry in catalog.items():
            entry["content_available"] = name in files or self.backend == "codex"
        return {
            "task": run["task"],
            "operator_authorizations": run.get("operator_authorizations", []),
            "files": files,
            "file_catalog": catalog,
            "external_evidence_id": (run.get("external_evidence") or {}).get("id"),
            "evidence_instructions": (
                "files contains bounded inline excerpts; file_catalog is the full verified manifest. "
                "Codex workers may read cataloged files relative to their current frozen evidence directory. "
                "For source claims cite the catalog path with optional :line; only cite contents you inspected. "
                "Binary metadata alone establishes presence/hash; inspect assets with suitable tools before visual claims. "
                "Cite command: only for supplied baseline/verification results. Private inspection "
                "commands are not recorded evidence; cite the inspected file instead. "
                "For unavailable/external evidence, state an uncertain hypothesis or a blocking objection "
                "with an empty evidence list, instead of citing uncataloged sources."
                " External evidence is frozen under __context__/ and includes origin/provenance metadata. "
                "Inspect and cite those catalog paths rather than the original external paths. "
                "These are read-only references, never writable project paths or plan-approval receipts."
            ),
            "candidate_id": run["candidate"]["id"],
            "baseline_results": run["baseline_results"],
            "verification": run["verification"],
            "generated_artifacts": run.get("artifact_packets", []),
            "review_context": {
                "approval": "__review__/approval.json",
                "before_prefix": "__review__/approved_baseline/",
                "changes": "__review__/changes.json",
                "approved_candidate_id": run["review_packet"]["approved_candidate_id"],
            }
            if run.get("review_packet")
            else None,
        }

    def _fresh(self, run):
        external = run.get("external_evidence")
        packet = run.get("review_packet")
        for artifact in run.get("artifact_packets", []):
            if self._capture(Path(artifact["directory"])) != artifact["snapshot"]:
                return False
        if packet and self._capture(Path(packet["directory"])) != packet["snapshot"]:
            return False
        return self._capture(self.root)["id"] == run["candidate"]["id"] and (
            not external
            or self._capture(Path(external["directory"])) == external["snapshot"]
        )

    def _pause(self, run, reason, resume_to, *, drift=False):
        for task in run["tasks"]:
            if task["id"] == run.get("current_task") and task["status"] != "completed":
                task.update(status="blocked", blockers=[reason])
        run.update(
            pipeline_status="blocked",
            error_log=reason,
            resume_to=resume_to,
            drift=drift,
            next="developer",
        )

    def _checks(self, run, checks, *, baseline=False):
        def execute(spec):
            legacy.log("verification", "$ " + " ".join(spec["argv"]))
            started = time.perf_counter()
            code, stdout, stderr = self.runner(
                spec["argv"],
                self.root,
                timeout_seconds=run["verification"]["timeout_seconds"],
            )
            result = {
                **spec,
                "exit_code": code,
                "elapsed_seconds": time.perf_counter() - started,
                "stdout": stdout,
                "stderr": stderr,
                "candidate_id": run["candidate"]["id"],
                "outcome": "passed" if code == 0 else "failed",
            }
            if (
                not baseline
                and code == 1
                and spec["source"] == "project"
                and run["baseline_policy"] == "allow_unchanged"
            ):
                old = next(
                    (
                        old
                        for old in run["baseline_results"]
                        if old["argv"] == spec["argv"]
                    ),
                    None,
                )
                if old and all(
                    old[key] == result[key] for key in ("exit_code", "stdout", "stderr")
                ):
                    result["outcome"] = "accepted_baseline"
            if stdout:
                print(stdout, flush=True)
            if stderr:
                print(stderr, flush=True)
            return result

        results = []
        started = time.perf_counter()
        for batch in check_batches(
            checks, run["verification"].get("parallel_groups", [])
        ):
            if len(batch) == 1:
                results.append(execute(batch[0]))
            else:
                with ThreadPoolExecutor(max_workers=self.config.concurrency) as pool:
                    results.extend(pool.map(execute, batch))
        # Restore declared check order regardless of group scheduling/completion.
        order = {tuple(spec["argv"]): index for index, spec in enumerate(checks)}
        results.sort(key=lambda r: order[tuple(r["argv"])])
        metrics = run.setdefault("telemetry", {})
        metrics["check_wall_seconds"] = (
            metrics.get("check_wall_seconds", 0.0) + time.perf_counter() - started
        )
        return results

    def _all_checks(self, run, task=None):
        checks = {
            tuple(argv): {
                "argv": argv,
                "purpose": "Required project check",
                "source": "project",
            }
            for argv in run["verification"]["commands"]
        }
        if task is None:
            for spec in run["plan_checks"]:
                checks[tuple(spec["argv"])] = spec
        items = [task] if task else run["tasks"]
        for item in items:
            for argv in item["checks"]:
                checks[tuple(argv)] = {
                    "argv": argv,
                    "purpose": f"Acceptance for {item['id']}",
                    "source": "plan",
                }
        return list(checks.values())

    def node_baseline(self, run):
        if not run["baseline_results"] or any(
            r["exit_code"] in (124, 127) for r in run["baseline_results"]
        ):
            specs = [
                {"argv": argv, "purpose": "Project baseline", "source": "project"}
                for argv in run["verification"]["commands"]
            ]
            run["baseline_results"] = self._checks(run, specs, baseline=True)
        run["candidate"] = self._capture(self.root)
        if any(result["exit_code"] in (124, 127) for result in run["baseline_results"]):
            self._pause(
                run,
                "Baseline environment unavailable; resolve missing tools/timeouts before planning\n"
                + "\n".join(
                    legacy.failure_text(r)
                    for r in run["baseline_results"]
                    if r["exit_code"] in (124, 127)
                ),
                "baseline",
            )
            return
        run["next"] = "discussion" if self.config.profile == "review" else "plan"

    def node_discussion(self, run):
        coordinator = self

        class Proxy:
            def run(self, role, instructions, payload):
                return coordinator._worker(run, role, instructions, payload)

        context = self._context(run) | {
            "discussion_checkpoint": run["discussion_checkpoint"]
        }
        context["developer_feedback"] = run.get("feedback", "")
        context["planning_generation"] = run.get("planning_refresh_generation", 0)
        if run.get("clarification"):
            context["clarification"] = run["clarification"]

        def progress(checkpoint):
            with self.lock:
                run["discussion_checkpoint"] = checkpoint
                self.store.save(run, export=False)

        remaining = self.config.planning_call_limit - run["planning_calls"]
        if remaining <= 0:
            self._pause(run, "Planning budget exhausted", "discussion")
            return
        result = DiscussionService(
            Proxy(), replace(self.config, planning_call_limit=remaining)
        ).run(run["task"], context, on_progress=progress)
        run["discussion"] = result
        run["discussion_checkpoint"] = result["checkpoint"]
        run["next"] = "plan" if can_synthesize(result, self.config) else "clarification"

    def node_clarification(self, run):
        answer = interrupt(
            {
                "kind": "clarification",
                "brief": run["discussion"].get("brief", ""),
                "objections": run["discussion"].get("objections", []),
                "draft_plan": run["architecture_plan"]
                if run.get("planning_questions")
                else "",
                "planning_questions": run.get("planning_questions", []),
                "question": "Provide missing requirements, or Pause.",
            }
        )
        if not isinstance(answer, str) or answer.strip() in {"", "Pause", "Pending"}:
            run.update(pipeline_status="paused", next="clarification")
            return
        run["clarification"] = answer
        run["task"] += "\nDeveloper clarification: " + answer
        if run.get("planning_questions"):
            run["feedback"] = answer
            run["next"] = "plan"
        else:
            run["next"] = "discussion"

    def node_plan(self, run):
        instructions = (
            "Synthesize an implementation-ready master plan. Return {plan: Markdown string, "
            "tasks: [{id,title,dependencies:[ids],allowed_paths:[exact relative file paths],"
            'acceptance_criteria:[strings],checks:[["program","arg1","arg2"]],manual_checks:[strings],'
            "specialist: feature|bugfix|refactor|tests}], commands:[{argv:[strings],purpose:string}],"
            "manual_checks:[strings],baseline_policy:require_clean|allow_unchanged}. "
            "Also return objection_resolutions:[{key,disposition,proposal,rationale,evidence:[catalog references],task_ids:[IDs]}] "
            "covering EVERY required_objections key exactly once. disposition must be proposed_decision, "
            "verification_requirement, approval_gate or needs_input. A design decision is a concrete proposed "
            "policy, not a demand for prior approval; map its implementation and tests to task_ids. "
            "approval_gate records that the coordinator must ask the developer to approve this document, "
            "with task_ids:[], not a reason to refuse synthesis. Preserve genuine planning_input blockers "
            "as needs_input questions; do not invent missing facts or authorizations. Keep all proposals "
            "explicitly unapproved. No reviewer consensus is required to write a proposal. "
            "Select concrete alternatives for every requested policy, including failure, capacity/overflow, "
            "rollback and saturation behavior when raised; avoid TODO or decide-later placeholders. "
            "Return file_operations:[{source,destination,action,task_id,allowed_metadata_edits:[strings]}]. "
            "Account for EVERY __context__/ source, including documents/assets, with one of copy_text, "
            "adapt_text, preserve, reference_only or not_selected. Sources must be exact catalog paths. "
            "copy_text/adapt_text require a text source, exact working-copy destination in the associated "
            "task's allowed_paths, and that task_id. Only adapt_text may list permitted metadata edits; "
            "spell out identifiers, display/progression fields and which authored pixels/timelines stay intact. "
            "preserve/reference_only/not_selected have destination:null, task_id:null, allowed_metadata_edits:[]. "
            "Binary previews/design assets stay immutable reference evidence: current execution writes UTF-8 "
            "source files. Never implicitly execute importers, replace format/roster reference files wholesale, "
            "or regenerate authored art. Explain exact import/reference choices and preservation checks. "
            "Every tracked work item must leave mandatory project checks passing before the next item. "
            "Each task must include size_estimate:{changed_lines:integer,response_bytes:integer,atomic_reason:string}. "
            f"Prefer at most {self.config.max_task_paths} allowed paths and {self.config.max_task_response_bytes} compact response bytes per task. "
            "Estimate actual changed text, not total source size. Split by coherent compile/test-passing increments. "
            "If a large atomic unit is necessary, explain why and how compact edits/frozen imports keep its response bounded. "
            "State verification boundaries and uncovered HTTP/input/display/concurrency surfaces; never equate compilation, "
            "a companion renderer or legal-path tests with tested production drawing or enjoyable progression. "
            "Group mutually dependent source changes and their test replacements into atomic work units, "
            "with ordered substeps inside a unit; do not depend on future items to fix current project checks. "
            "Use independent automated review for source/manifest inspection, not human manual preconditions "
            "between tasks. Human manual/physical checks run at the end. "
            "At most 100 work items; dependencies must be acyclic. Each task needs automated "
            "checks or explicit manual checks, and acceptance criteria. No glob paths. "
            "Do not claim approval. Preserve unresolved blocking objections. Use only evidence "
            "provided. No implementation writes, shell effects, or publication."
        )
        instructions += PLANNING_RULES + (
            " Include request_basis:string on every task, linking it to a requested outcome "
            "or necessary verification. Keep existing task IDs for the same work; use new IDs "
            "for newly discovered work. Return design_changes:[{kind:dependency|abstraction,"
            "description,reason,paths:[exact allowed paths]}] for necessary new dependencies "
            "or abstractions, or [] when none. Explain necessity before approval."
        )
        context = self._context(run)
        payload = context | {
            # Checkpoint job/error history is coordinator bookkeeping, not peer
            # reasoning. In particular, old CLI errors can echo entire prompts.
            "discussion": {
                key: value
                for key, value in run["discussion"].items()
                if key != "checkpoint"
            },
            "feedback": run.get("feedback", ""),
            "required_objections": required_objections(run["discussion"]),
        }
        reservation = digest(
            {"role": "architect", "instructions": instructions, "payload": payload}
        )
        reservations = run.setdefault("planning_call_reservations", {})
        override = run.get("plan_proposal_override")
        if override:
            original = run["worker_jobs"].get(override["source_receipt"], {})
            if (
                original.get("status") != "completed"
                or digest(original["result"]) != override["source_result_digest"]
                or digest(override["proposal"]) != override["proposal_digest"]
            ):
                raise ValueError("Operator proposal provenance changed")
            result = override["proposal"]
        elif reservation not in reservations:
            if (
                run["planning_calls"] + run["discussion_checkpoint"].get("calls", 0)
                >= self.config.planning_call_limit
            ):
                self._pause(
                    run, "Planning budget exhausted; no automatic reset", "plan"
                )
                return
            run["planning_calls"] += 1
            reservations[reservation] = {"plan_revision": run["plan_revision"] + 1}
            self.store.save(run)
        if not override:
            result = self._worker(run, "architect", instructions, payload)
        result = normalize_plan_checks(result)
        if not isinstance(result.get("plan"), str) or not result["plan"].strip():
            raise ValueError("Planner returned no technical plan")
        tasks = validate_tasks(result.get("tasks"))
        design_changes = result.get("design_changes", [])
        guardrail_report = inspect_plan(
            tasks, result.get("commands", []), design_changes
        )
        changes = revision_changes(run["tasks"], tasks, run.get("retired_tasks", []))
        responses, operations = validate_plan_responses(
            result, run["discussion"], tasks, context
        )
        sizing = size_tasks(
            tasks,
            context["file_catalog"],
            path_limit=self.config.max_task_paths,
            byte_limit=self.config.max_task_response_bytes,
        )
        previous_approval = copy.deepcopy(run.get("approval"))
        previous_digest = run.get("plan_digest")
        architecture_plan = result["plan"] + render_plan_handoff(responses, operations)
        for item in tasks:
            for relative in item["allowed_paths"]:
                if relative == EVIDENCE_PREFIX.rstrip("/") or relative.startswith(
                    EVIDENCE_PREFIX
                ):
                    raise ValueError(
                        "External context is read-only and cannot be an implementation target"
                    )
                absolute = (self.root / relative).resolve()
                if (
                    absolute.is_relative_to(Path(__file__).parent)
                    or absolute == Path(__file__).parents[1] / "copilot_pipeline.py"
                ):
                    raise ValueError(
                        "A running coordinator cannot rewrite its own executable sources; use a separate implementation session"
                    )
                if (
                    relative in {".copilot-pipeline.toml", ".architech-pipeline.toml"}
                    and relative not in run["allowed_control_paths"]
                ):
                    raise ValueError(
                        f"Control file {relative} requires explicit --allow-control-file authorization"
                    )
        if len(tasks) > 100 or any(
            not item["checks"] and not item["manual_checks"] for item in tasks
        ):
            raise ValueError(
                "Every task needs acceptance verification; maximum 100 tasks"
            )
        # Never accept model-supplied completion, attempts, or evidence.
        old_tasks = {
            task["id"]: task for task in [*run.get("retired_tasks", []), *run["tasks"]]
        }
        for task in tasks:
            task.update(status="pending", attempts=0, evidence=[], blockers=[])
            old = old_tasks.get(task["id"])
            if old:
                task["attempts"] = old["attempts"]
                same_spec = all(
                    old.get(key) == task.get(key)
                    for key in (
                        "dependencies",
                        "allowed_paths",
                        "acceptance_criteria",
                        "checks",
                        "manual_checks",
                        "specialist",
                        "request_basis",
                    )
                )
                if same_spec and old["status"] == "completed":
                    task.update(
                        status="completed",
                        evidence=old["evidence"],
                        evidence_stale=True,
                    )
        contract = {
            key: result[key] for key in ("commands", "manual_checks", "baseline_policy")
        }
        parsed = legacy.parse_plan_verification(
            "```verification\n" + json.dumps(contract) + "\n```"
        )
        run["history"].append(
            {
                "plan_revision": run["plan_revision"],
                "tasks": run["tasks"],
                "plan": run["architecture_plan"],
            }
        )
        run.pop("plan_proposal_override", None)
        retired = {t["id"]: t for t in run.get("retired_tasks", [])}
        retired.update(
            {
                t["id"]: copy.deepcopy(t)
                for t in run["tasks"]
                if t["id"] in changes["removed"]
            }
        )
        for task in tasks:
            retired.pop(task["id"], None)
        run.update(
            task_changes=changes,
            retired_tasks=list(retired.values()),
            guardrail_report=guardrail_report,
            design_changes=design_changes,
            architecture_plan=architecture_plan,
            task_sizing=sizing,
            plan_delta=plan_delta(
                run,
                architecture_plan,
                tasks,
                contract,
                operations,
                responses,
                design_changes,
            ),
            plan_manual_checks=contract["manual_checks"],
            error_log="",
            objection_resolutions=responses,
            file_operations=operations,
            planning_questions=[
                item["proposal"]
                for item in responses
                if item["disposition"] == "needs_input"
            ],
            tasks=tasks,
            plan_revision=run["plan_revision"] + 1,
            approval=None,
            **parsed,
            next="clarification"
            if any(item["disposition"] == "needs_input" for item in responses)
            else "approval",
            pipeline_status="planning",
        )
        run["manual_results"] = []
        run["manual_checks"] = list(
            dict.fromkeys(
                run["verification"]["manual_checks"]
                + parsed["manual_checks"]
                + [check for task in tasks for check in task["manual_checks"]]
            )
        )
        run["plan_digest"] = digest(
            {
                "plan": architecture_plan,
                "tasks": tasks,
                "contract": contract,
                "external_evidence_id": (run.get("external_evidence") or {}).get("id"),
                "objection_resolutions": responses,
                "file_operations": operations,
                "design_changes": design_changes,
            }
        )
        if (
            previous_approval
            and not run["plan_delta"]["material"]
            and not run.get("feedback")
            and not run["planning_questions"]
            and previous_approval.get("source") == "developer"
            and previous_approval.get("plan_digest") == previous_digest
            and previous_approval.get("candidate_id") == run["candidate"]["id"]
        ):
            run["approval"] = previous_approval | {
                "plan_digest": run["plan_digest"],
                "carried_forward_from": previous_approval["plan_digest"],
            }
            run["history"].append(
                {
                    "cosmetic_approval_carry_forward": {
                        "previous": previous_approval["plan_digest"],
                        "current": run["plan_digest"],
                    }
                }
            )
            run["next"] = "select"
            run["approved_task_contracts"] = {t["id"]: task_contract(t) for t in tasks}

    def node_approval(self, run):
        if run.get("planning_questions"):
            run["next"] = "clarification"
            return
        answer = interrupt(
            {
                "kind": "approval",
                "guardrails": run.get("guardrail_report", {}),
                "task_changes": run.get("task_changes", {}),
                "planning_recommendation": run.get("planning_recommendation"),
                "parallel_groups": run["verification"].get("parallel_groups", []),
                "artifact_producers": run["verification"].get("artifact_producers", []),
                "task_sizing": run.get("task_sizing", []),
                "plan_delta": run.get("plan_delta", {}),
                "verification_boundaries": evidence_matrix(run),
                "plan": run["architecture_plan"],
                "tasks": run["tasks"],
                "checks": self._all_checks(run),
                "manual_checks": run["manual_checks"],
                "baseline_policy": run["baseline_policy"],
                "allowed_control_paths": run["allowed_control_paths"],
                "proposed_decisions": run.get("objection_resolutions", []),
                "file_operations": run.get("file_operations", []),
                "question": "Approved, revision feedback, or Pause",
            }
        )
        if not self._fresh(run):
            self._pause(
                run,
                "Workspace changed during planning; previous approval is invalid",
                "plan",
                drift=True,
            )
        elif answer == "Approved":
            run["approved_task_contracts"] = {
                t["id"]: task_contract(t) for t in run["tasks"]
            }
            run["approval"] = {
                "plan_digest": run["plan_digest"],
                "candidate_id": run["candidate"]["id"],
                "source": "developer",
            }
            run["next"] = "select"
            run["pipeline_status"] = "executing"
        elif not isinstance(answer, str) or answer.strip() in {"Pause", "Pending", ""}:
            run.update(pipeline_status="paused", next="approval")
        else:
            run["feedback"] = answer
            run["next"] = "discussion" if self.config.profile == "review" else "plan"

    def node_select(self, run):
        if not run["approval"] or run["approval"]["plan_digest"] != run["plan_digest"]:
            run["next"] = "approval"
            return
        if not self._fresh(run):
            self._pause(
                run, "Workspace drift before selecting work", "plan", drift=True
            )
            return
        items = ready_tasks(run["tasks"])
        if not items:
            if all(item["status"] == "completed" for item in run["tasks"]):
                run["next"] = "final_verify"
            else:
                self._pause(
                    run,
                    "No unblocked work items; inspect dependencies and blockers",
                    "select",
                )
            return
        run["current_task"] = items[0]["id"]
        items[0]["status"] = "ready"
        # Record baselines for new acceptance commands before their files exist.
        known = {tuple(item["argv"]) for item in run["baseline_results"]}
        missing = [
            check
            for check in self._all_checks(run, items[0])
            if tuple(check["argv"]) not in known
        ]
        run["baseline_results"] += self._checks(run, missing, baseline=True)
        run["next"] = "implement"

    def _task(self, run):
        return next(item for item in run["tasks"] if item["id"] == run["current_task"])

    def node_implement(self, run):
        task = self._task(run)
        operation = (
            f"{run['run_id']}/{run['plan_revision']}/{task['id']}/{task['attempts']}"
        )
        existing_effect = self.store.get_effect(operation)
        if not existing_effect and not self._fresh(run):
            self._pause(
                run, "Workspace drift before implementation", "plan", drift=True
            )
            return
        if not run["approval"] or run["approval"]["plan_digest"] != run["plan_digest"]:
            run["next"] = "approval"
            return
        if task["attempts"] and not run.get("repair_reserved") and not existing_effect:
            if run["repair_count"] >= self.config.max_repairs:
                self._pause(run, "Shared repair budget exhausted", "diagnose")
                return
            run["repair_count"] += 1
        task["status"] = "running"
        run["active_operation"] = operation
        receipts = [
            job
            for job in run["worker_jobs"].values()
            if job.get("operation_id") == operation and job["status"] == "completed"
        ]
        if existing_effect and not receipts:
            raise RuntimeError(
                "Interrupted write has no matching model receipt; reconcile explicitly"
            )
        saved_proposal = run.get("implementation_proposals", {}).get(operation)
        viable_receipts = [job for job in receipts if job["result"].get("changes")]
        if existing_effect and not saved_proposal and len(viable_receipts) != 1:
            raise ValueError(
                "Interrupted implementation requires one unambiguous saved proposal"
            )
        result = (
            (saved_proposal or viable_receipts[0]["result"])
            if existing_effect
            else self._worker(
                run,
                task["specialist"],
                IMPLEMENTATION_INSTRUCTIONS,
                self._context(run)
                | {
                    "item": task,
                    "plan": run["architecture_plan"],
                    "errors": run["error_log"],
                    "approved_file_operations": run.get("file_operations", []),
                    "approved_design_changes": run.get("design_changes", []),
                    "return_recovery": run.get("implementation_return_recovery")
                    if run.get("implementation_return_recovery", {}).get("operation")
                    == operation
                    else None,
                },
            )
        )
        changes = result.get("changes")
        if not isinstance(changes, list):
            raise TypeError("Implementation requires a changes array")
        if not changes:
            raise ValueError("Implementation returned no file changes")
        if not (existing_effect and saved_proposal):
            view, _, catalog = self._view(
                run["candidate"], run.get("external_evidence"), run.get("review_packet")
            )
            changes = expand_changes(
                changes,
                task["allowed_paths"],
                run["candidate"],
                view,
                catalog,
                run.get("file_operations", []),
            )
            before = {
                c["path"]: (view / c["path"]).read_text(encoding="utf-8")
                for c in changes
                if dependency_manifest(c["path"])
                and c["path"] in run["candidate"]["files"]
            }
            unexpected = undeclared_dependencies(
                changes, before, run.get("design_changes", [])
            )
            if unexpected:
                self._pause(
                    run,
                    "Dependency changes require a justified plan revision before applying: "
                    + ", ".join(unexpected),
                    "plan",
                    drift=True,
                )
                return
            result = {"changes": changes, "summary": result.get("summary", "")}
            # Persist fully expanded intent before the first journaled write. Replay
            # never applies a literal edit to an already modified destination.
            run.setdefault("implementation_proposals", {})[operation] = result
            self.store.save(run)
        previous = run["candidate"]
        after = apply_changes(
            self.root, changes, task["allowed_paths"], previous, self.store, operation
        )
        task["attempts"] += 1
        task["status"] = "running"
        task["summary"] = result.get("summary", "")
        run["candidate"] = after
        run["artifact_packets"] = []
        run["manual_results"] = []
        run.pop("active_operation", None)
        run.pop("repair_reserved", None)
        for old in run["tasks"]:
            if old["status"] == "completed":
                old["evidence_stale"] = True
        run.update(next="verify", pipeline_status="verifying", final_pass=False)

    def _review(self, run, results, *, final=False):
        packet = run.get("review_packet")
        if (
            not packet
            or packet["candidate_id"] != run["candidate"]["id"]
            or packet["approved_candidate_id"] != run["approval"]["candidate_id"]
        ):
            run["review_packet"] = build_review_context(self.store, run)
        task = (
            self._task(run)
            if not final
            else {
                "id": "all",
                "acceptance_criteria": [
                    c for task in run["tasks"] for c in task["acceptance_criteria"]
                ],
            }
        )
        payload = self._context(run) | {
            "item": task,
            "tasks": run["tasks"],
            "results": results,
            "plan": run["architecture_plan"],
            "verification_boundaries": evidence_matrix(run),
            "review_phase": "automated_pre_manual",
            "approved_design_changes": run.get("design_changes", []),
            "deferred_manual_checks": run["manual_checks"],
        }
        context = payload | {"baseline_results": payload["baseline_results"] + results}
        recovery = run.get("review_recovery")
        if recovery and recovery["binding"] != self._verification_binding(
            run, final=final
        ):
            recovery = None

        refresh = run.get("review_context_refresh")
        if refresh and refresh["binding"] != self._verification_binding(
            run, final=final
        ):
            refresh = None

        def review(role):
            receipt_reused = False
            if recovery:
                saved = recovery["reviews"][role]
                original = run["worker_jobs"].get(saved["receipt"], {})
                if (
                    original.get("status") != "completed"
                    or digest(original.get("result")) != saved["result_digest"]
                ):
                    raise ValueError("Recovered review receipt changed")
                receipt_reused = True
                value = copy.deepcopy(original["result"])
                for finding, blocking in zip(
                    value["findings"], saved["blocking"], strict=True
                ):
                    finding["blocking"] = blocking
            elif refresh:
                saved = refresh["reviews"][role]
                job = run["worker_jobs"].get(saved["receipt"], {})
                if (
                    job.get("status") != "completed"
                    or digest(job.get("result")) != saved["result_digest"]
                ):
                    raise ValueError("Review refresh receipt changed")
                if job["result"]["passed"]:
                    receipt_reused = True
                    value = job["result"]
                else:
                    value = self._worker(
                        run,
                        role,
                        instructions_for(role),
                        payload | {"previous_review": job["result"]},
                    )
            else:
                value = self._worker(run, role, instructions_for(role), payload)
            value = validate_review(value, context)
            if receipt_reused:
                with self.lock:
                    hits = run.setdefault("telemetry", {}).setdefault("cache_hits", {})
                    hits["review_receipt_reuse"] = (
                        hits.get("review_receipt_reuse", 0) + 1
                    )
                    self.store.save(run)
            return {"role": role, "candidate_id": run["candidate"]["id"], **value}

        with ThreadPoolExecutor(max_workers=self.config.concurrency) as pool:
            return list(pool.map(review, ("code_reviewer", "acceptance_reviewer")))

    def _verification_binding(self, run, *, final=False):
        return digest(
            {
                "candidate": run["candidate"]["id"],
                "task": None if final else run["current_task"],
                "final": final,
                "approval": run["approval"],
                "checks": self._all_checks(run, None if final else self._task(run)),
                "baseline_policy": run["baseline_policy"],
                "baseline_results": run["baseline_results"],
                "verification": run["verification"],
            }
        )

    def _verify(self, run, *, final=False):
        if not self._fresh(run):
            self._pause(
                run, "Candidate changed before verification", "plan", drift=True
            )
            return
        binding = self._verification_binding(run, final=final)
        record = run.get("verification_record", {})
        if (
            record.get("pending_review") is True
            and record.get("binding") == binding
            and record.get("results_digest") == digest(run["verification_results"])
        ):
            results = run["verification_results"]
        else:
            results = self._checks(
                run, self._all_checks(run, None if final else self._task(run))
            )
        if not self._fresh(run):
            self._pause(
                run,
                "A test or external process changed candidate inputs; verification invalidated",
                "plan",
                drift=True,
            )
            return
        # Persist completed command evidence before any reviewer can fail validation.
        run["reviews"] = []
        run["verification_results"] = results
        run["verification_record"] = {
            "binding": binding,
            "results_digest": digest(results),
            "pending_review": True,
        }
        self.store.save(run)
        failures = [
            legacy.failure_text(result)
            for result in results
            if result["outcome"] == "failed"
        ]
        if failures:
            run["verification_record"]["pending_review"] = False
            run.update(
                error_log="\n\n".join(failures), next="diagnose", final_pass=final
            )
            metrics = run.setdefault("telemetry", {})
            metrics["reviews_skipped_failed_checks"] = (
                metrics.get("reviews_skipped_failed_checks", 0) + 2
            )
            return
        from .artifacts import produce

        run["final_pass"] = final
        packets = produce(self, run)
        if packets is None:
            return
        run["artifact_packets"] = packets
        reviews = self._review(run, results, final=final)
        if not self._fresh(run):
            self._pause(
                run,
                "Candidate changed during review; review invalidated",
                "plan",
                drift=True,
            )
            return
        run["verification_results"] = results
        run["reviews"] = reviews
        run["verification_record"]["pending_review"] = False
        failures = [
            legacy.failure_text(result)
            for result in results
            if result["outcome"] == "failed"
        ]
        failures += [json.dumps(review) for review in reviews if not review["passed"]]
        if failures:
            run.update(
                error_log="\n\n".join(failures), next="diagnose", final_pass=final
            )
        elif final:
            for task in run["tasks"]:
                task["evidence_stale"] = False
                task["final_candidate_id"] = run["candidate"]["id"]
            run.update(
                error_log="",
                next="delivery",
                final_pass=True,
            )
        else:
            run.update(error_log="", next="task_done")

    def node_verify(self, run):
        self._verify(run)

    def node_final_verify(self, run):
        self._verify(run, final=True)

    def node_diagnose(self, run):
        if run["diagnosis_calls"] >= self.config.diagnosis_call_limit:
            self._pause(run, "Diagnosis budget exhausted", "diagnose")
            return
        if any(
            result["exit_code"] in (124, 127) for result in run["verification_results"]
        ):
            self._pause(
                run,
                run["error_log"],
                "final_verify" if run.get("final_pass") else "verify",
            )
            return
        result = self._worker(
            run,
            "diagnostician",
            "Diagnose the evidence before any repair. Return {route:repair_implementation|improve_tests|investigate|"
            "request_environment_action|request_developer_input|revise_plan|stop,task_id:string,reason:string}. "
            "Only choose an existing task. Use revise_plan for changes outside approved paths/scope. "
            "Do not propose proceeding despite failures.",
            self._context(run)
            | {
                "errors": run["error_log"],
                "tasks": run["tasks"],
                "reviews": run.get("reviews", []),
            },
        )
        run["diagnosis_calls"] += 1
        route = result.get("route")
        if route not in {
            "repair_implementation",
            "improve_tests",
            "investigate",
            "request_environment_action",
            "request_developer_input",
            "revise_plan",
            "stop",
        }:
            raise ValueError("Diagnosis returned an invalid route")
        flags = {
            "approved": bool(run["approval"]),
            "snapshot_fresh": self._fresh(run),
            "retry_count": run["repair_count"],
            "max_repairs": self.config.max_repairs,
            "implementation_defect": route == "repair_implementation",
            "tests_missing": route == "improve_tests",
            "scope_changed": route == "revise_plan",
            "environment_blocked": route == "request_environment_action",
            "needs_developer_input": route == "request_developer_input",
            "uncertain": route == "investigate",
            "cancelled": route == "stop",
        }
        decision = choose_route(flags, self.decision_service, self.config.decision_mode)
        run["decisions"].append({"facts": flags, **decision})
        route = decision["route"]
        if route in {"repair_implementation", "improve_tests"}:
            target = next(
                (task for task in run["tasks"] if task["id"] == result.get("task_id")),
                None,
            )
            if target is None:
                raise ValueError("Diagnosis referred to an unknown work item")
            run["repair_count"] += 1
            run["repair_reserved"] = True
            run["current_task"] = target["id"]
            target["status"] = "running"
            if route == "improve_tests":
                target["specialist"] = "tests"
            run["manual_results"] = []
            run["next"] = "implement"
        elif route == "revise_plan":
            run.update(
                approval=None,
                feedback=result.get("reason", run["error_log"]),
                next="plan",
            )
        elif route == "investigate":
            run["error_log"] += "\nInvestigation: " + str(result.get("reason", ""))
            run["next"] = "diagnose"
        else:
            self._pause(
                run,
                result.get("reason", "Unresolved diagnosis") + "\n" + run["error_log"],
                "diagnose"
                if route == "stop"
                else ("final_verify" if run.get("final_pass") else "verify"),
            )

    def node_task_done(self, run):
        task = self._task(run)
        task.update(status="completed", blockers=[], evidence_stale=False)
        task["evidence"].append(
            {
                "candidate_id": run["candidate"]["id"],
                "checks": run["verification_results"],
                "reviews": run["reviews"],
            }
        )
        run["next"] = "pause_item" if run["pause_after_item"] else "select"

    def node_pause_item(self, run):
        answer = interrupt(
            {
                "kind": "task_boundary",
                "completed": run["current_task"],
                "question": "Continue or Pause",
            }
        )
        if answer != "Continue":
            run.update(pipeline_status="paused", next="pause_item")
        else:
            run["next"] = "select"

    def node_developer(self, run):
        answer = interrupt(
            {
                "kind": "blocked",
                "reason": run["error_log"],
                "resume_to": run["resume_to"],
                "question": "Replan (accept current workspace as new input), Retry, or Pause",
            }
        )
        if answer == "Replan":
            run["candidate"] = self._capture(self.root)
            run.update(
                approval=None,
                next="plan",
                pipeline_status="planning",
                feedback=run["error_log"],
                drift=False,
            )
        elif answer == "Retry" and not run.get("drift"):
            for task in run["tasks"]:
                if (
                    task["id"] == run.get("current_task")
                    and task["status"] == "blocked"
                ):
                    task.update(status="running", blockers=[])
            run["next"] = run["resume_to"]
        else:
            run.update(pipeline_status="paused", next="developer")

    def node_delivery(self, run):
        run["delivery"] = export_handoff(self.root, run, self.store)
        pending = [g for g in gates(run) if g["pending"]]
        if not pending:
            run["next"] = "complete"
        elif (
            run.get("device_checks_deferred")
            and run.get("device_deferred_candidate_id") == run["candidate"]["id"]
            and all(g["kind"] == "device" for g in pending)
        ):
            run.update(pipeline_status="awaiting_device", next="end")
        else:
            run["next"] = "manual"

    def node_manual(self, run):
        if not self._fresh(run):
            self._pause(
                run, "Candidate changed before manual confirmation", "plan", drift=True
            )
            return
        for group in gates(run):
            if not group["pending"]:
                continue
            answer = interrupt(
                {
                    "kind": "manual",
                    "category": group["kind"],
                    "owner": group["owner"],
                    "check": group["checks"][0]
                    if len(group["checks"]) == 1
                    else f"Confirm all {group['kind']} checks below",
                    "checks": group["pending"],
                    "can_defer": group["can_defer"],
                    "candidate_id": run["candidate"]["id"],
                    "question": "Passed (all listed checks), Failed: details, Pending"
                    + (", or Defer device checks" if group["can_defer"] else ""),
                }
            )
            if not self._fresh(run):
                self._pause(
                    run, "Candidate changed during manual check", "plan", drift=True
                )
                return
            if answer == "Passed":
                run["manual_results"] += [
                    {
                        "check": check,
                        "kind": group["kind"],
                        "outcome": "passed",
                        "notes": "Confirmed by developer",
                        "target_snapshot_id": run.get("delivery", {})
                        .get("integration", {})
                        .get("target_snapshot", {})
                        .get("id"),
                        "candidate_id": run["candidate"]["id"],
                    }
                    for check in group["pending"]
                ]
                run["next"] = (
                    "manual" if any(g["pending"] for g in gates(run)) else "delivery"
                )
                return
            elif answer in {"Defer", "Defer device checks"} and group["can_defer"]:
                run["device_checks_deferred"] = True
                run["device_deferred_candidate_id"] = run["candidate"]["id"]
                run["next"] = "delivery"
                return
            elif isinstance(answer, str) and answer.startswith("Failed"):
                run["manual_results"] = []
                run.update(
                    error_log=f"Manual {group['kind']} check failed: {answer}",
                    next="diagnose",
                )
                return
            else:
                run.update(pipeline_status="awaiting_manual", next="manual")
                return
        run["next"] = "delivery"

    def node_complete(self, run):
        if not self._fresh(run) or not run.get("final_pass"):
            self._pause(
                run,
                "Completion evidence is stale",
                "final_verify",
                drift=not self._fresh(run),
            )
            return
        candidate_id = run["candidate"]["id"]
        approval = run.get("approval") or {}
        if (
            approval.get("source") != "developer"
            or approval.get("plan_digest") != run["plan_digest"]
        ):
            raise ValueError("Completion requires approval of the current plan")
        expected = {tuple(spec["argv"]) for spec in self._all_checks(run)}
        recorded = {tuple(spec["argv"]) for spec in run["verification_results"]}
        if recorded != expected or any(
            result.get("candidate_id") != candidate_id
            or result["outcome"] not in {"passed", "accepted_baseline"}
            for result in run["verification_results"]
        ):
            raise ValueError(
                "Completion requires current evidence for every approved check"
            )
        if {result["role"] for result in run["reviews"]} != {
            "code_reviewer",
            "acceptance_reviewer",
        } or any(
            not result["passed"] or result["candidate_id"] != candidate_id
            for result in run["reviews"]
        ):
            raise ValueError(
                "Completion requires independent reviews of the current candidate"
            )
        passed = {
            result["check"]
            for result in run["manual_results"]
            if result["outcome"] == "passed"
            and result.get("candidate_id") == candidate_id
        }
        if passed != set(run["manual_checks"]) or any(g["pending"] for g in gates(run)):
            raise ValueError(
                "Completion requires current developer manual confirmations"
            )
        if any(task["status"] != "completed" for task in run["tasks"]):
            raise ValueError("Cannot complete with unfinished work items")
        run.update(pipeline_status="completed", next="end", error_log="")
        if run["publication"]:
            # Publication is coordinator-owned and deliberately separate from worker tools.
            from .publication import publish

            run["pr_url"] = publish(self.root, run, self.store, self.runner)
