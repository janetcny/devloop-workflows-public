"""Verified handoff artifacts and explicit, journaled integration into another root."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .assurance import manual_groups
from .evidence import (
    _read_bytes,
    _safe_target,
    apply_changes,
    capture_snapshot,
    snapshot_diff,
)
from .persistence import workspace_lease
from .tracker import validate_path


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def ready(run):
    candidate = run.get("candidate", {}).get("id")
    approval = run.get("approval") or {}
    if (
        not run.get("final_pass")
        or approval.get("source") != "developer"
        or approval.get("plan_digest") != run.get("plan_digest")
        or not run.get("tasks")
        or any(t["status"] != "completed" for t in run["tasks"])
    ):
        raise ValueError(
            "Delivery requires approved, completed implementation and final automated verification"
        )
    expected = {tuple(c) for c in run["verification"]["commands"]}
    expected |= {tuple(c["argv"]) for c in run.get("plan_checks", [])}
    expected |= {tuple(c) for t in run["tasks"] for c in t["checks"]}
    results = run.get("verification_results", [])
    if {tuple(c["argv"]) for c in results} != expected or any(
        c.get("candidate_id") != candidate
        or c.get("outcome") not in {"passed", "accepted_baseline"}
        for c in results
    ):
        raise ValueError(
            "Delivery requires current evidence for every approved command"
        )
    reviews = run.get("reviews", [])
    if {r["role"] for r in reviews} != {"code_reviewer", "acceptance_reviewer"} or any(
        not r["passed"] or r.get("candidate_id") != candidate for r in reviews
    ):
        raise ValueError("Delivery requires both passing current reviews")


def gates(run):
    candidate = run.get("candidate", {}).get("id")
    integration = run.get("delivery", {}).get("integration", {})
    target_id = (
        integration.get("target_snapshot", {}).get("id")
        if integration.get("candidate_id") == candidate
        else None
    )
    result = []
    for group in manual_groups(
        run.get("manual_checks", []),
        run.get("verification", {}).get("manual_groups", []),
    ):
        confirmed = {
            r["check"]
            for r in run.get("manual_results", [])
            if r.get("outcome") == "passed"
            and r.get("candidate_id") == candidate
            and (
                group["kind"] != "device"
                or not target_id
                or r.get("target_snapshot_id") == target_id
            )
        }
        result.append(
            {**group, "pending": [c for c in group["checks"] if c not in confirmed]}
        )
    return result


def delivery_status(run):
    tasks = run.get("tasks", [])
    complete = bool(tasks) and all(t.get("status") == "completed" for t in tasks)
    current = run.get("candidate", {}).get("id")
    try:
        ready(run)
        verified = True
    except (ValueError, KeyError):
        verified = False
    manual = gates(run)
    desktop_pending = [
        c for g in manual if g["kind"] == "desktop" for c in g["pending"]
    ]
    device_pending = [c for g in manual if g["kind"] == "device" for c in g["pending"]]
    integration = run.get("delivery", {}).get("integration", {})
    return {
        "implementation": {
            "status": "completed" if complete else "in_progress",
            "owner": "pipeline",
            "next_action": "none" if complete else "Finish approved work items",
        },
        "automated_verification": {
            "status": "passed" if verified else "pending",
            "owner": "pipeline",
            "next_action": "none"
            if verified
            else "Run current checks and independent reviews",
        },
        "desktop_review": {
            "status": "pending"
            if desktop_pending
            else "not_required"
            if not any(g["kind"] == "desktop" for g in manual)
            else "confirmed",
            "owner": "developer",
            "next_action": desktop_pending or "none",
        },
        "handoff": {
            "status": "prepared"
            if run.get("delivery", {}).get("candidate_id") == current
            else "pending",
            "owner": "pipeline",
            "next_action": "none"
            if run.get("delivery", {}).get("candidate_id") == current
            else "Export a verified handoff",
        },
        "integration": {
            "status": integration.get("status", "not_requested")
            if integration.get("candidate_id") == current
            else "not_requested",
            "owner": "developer",
            "next_action": "none"
            if integration.get("status") == "verified"
            else "Resolve target verification failures"
            if integration.get("status") == "verification_failed"
            else "Reconcile/resume the journaled target operation"
            if integration.get("status") in {"applying", "applied_pending_verification"}
            else "Choose an explicit target; integrate and verify there",
        },
        "device_validation": {
            "status": "deferred"
            if device_pending
            and run.get("device_checks_deferred")
            and run.get("device_deferred_candidate_id") == current
            else "pending"
            if device_pending
            else "not_required"
            if not any(g["kind"] == "device" for g in manual)
            else "confirmed",
            "owner": "developer",
            "next_action": device_pending or "none",
        },
        "fully_delivered": verified
        and not desktop_pending
        and not device_pending
        and integration.get("status") == "verified"
        and integration.get("candidate_id") == current,
    }


def handoff_scope(run, store, paths):
    """Recover carried-forward scope from durable, content-bound approvals.

    Replanning may replace the task list, but does not revoke completed file
    effects. Historical path permission alone is insufficient: retain only an
    identical file from a completed, checked and independently reviewed task,
    or an exact postimage from a recorded operator authorization.
    """
    current = run["candidate"]["files"]
    allowed = {p for task in run["tasks"] for p in task["allowed_paths"]}
    scope = {
        p: {"kind": "current_plan", "plan_digest": run["plan_digest"]}
        for p in paths if p in allowed
    }
    missing = set(paths) - scope.keys()
    if not missing:
        return scope
    with store._connect() as db:
        rows = db.execute(
            "SELECT id,payload FROM events WHERE kind='checkpoint' ORDER BY id"
        )
        for event_id, payload in rows:
            saved = store._decode(db, payload)
            approval = saved.get("approval") or {}
            if (
                saved.get("run_id") != run["run_id"]
                or saved.get("root") != run["root"]
                or saved.get("initial_candidate") != run["initial_candidate"]
                or approval.get("source") != "developer"
                or approval.get("plan_digest") != saved.get("plan_digest")
            ):
                continue
            candidate = saved.get("candidate", {})
            for task in saved.get("tasks", []):
                if task.get("status") != "completed":
                    continue
                verified = any(
                    evidence.get("candidate_id") == candidate.get("id")
                    and evidence.get("checks")
                    and all(
                        check.get("candidate_id") == candidate.get("id")
                        and check.get("outcome") in {"passed", "accepted_baseline"}
                        for check in evidence["checks"]
                    )
                    and {r.get("role") for r in evidence.get("reviews", [])}
                    == {"code_reviewer", "acceptance_reviewer"}
                    and all(
                        r.get("passed") is True
                        and r.get("candidate_id") == candidate.get("id")
                        for r in evidence["reviews"]
                    )
                    for evidence in task.get("evidence", [])
                )
                if not verified:
                    continue
                for path in missing & set(task["allowed_paths"]):
                    if candidate.get("files", {}).get(path) == current.get(path):
                        scope[path] = {
                            "kind": "completed_task", "event_id": event_id,
                            "plan_digest": approval["plan_digest"],
                            "task_id": task["id"], "candidate_id": candidate["id"],
                        }
            for authorization in saved.get("operator_authorizations", []):
                if (
                    authorization not in run.get("operator_authorizations", [])
                    or authorization.get("source") != "operator_cli"
                    or authorization.get("new_candidate_id") != candidate.get("id")
                    or not authorization.get("manifest_sha256")
                ):
                    continue
                updates = authorization.get("workspace_updates", {})
                for path in missing & updates.keys():
                    after = updates[path].get("after")
                    if after == current.get(path) == candidate.get("files", {}).get(path):
                        scope[path] = {
                            "kind": "operator_authorization", "event_id": event_id,
                            "manifest_sha256": authorization["manifest_sha256"],
                            "candidate_id": candidate["id"],
                        }
            missing -= scope.keys()
            if not missing:
                break
    if missing:
        raise ValueError("Delivery contains changes outside approved paths")
    return scope


def export_handoff(root, run, store, destination=None):
    ready(run)
    root = Path(root).resolve()
    if capture_snapshot(root) != run["candidate"]:
        raise ValueError("Source candidate drift before delivery")
    initial = run.get("initial_candidate")
    if not initial:
        raise ValueError("Delivery needs the original source snapshot")
    changed = snapshot_diff(initial, run["candidate"])
    scope = handoff_scope(run, store, changed)
    manifest = {
        "schema_version": 1,
        "run_id": run["run_id"],
        "candidate_id": run["candidate"]["id"],
        "plan_digest": run["plan_digest"],
        "path_authorizations": scope,
        "checks": run["verification_results"],
        "manual_gates": gates(run),
        "device_checks_deferred": bool(
            run.get("device_checks_deferred")
            and run.get("device_deferred_candidate_id") == run["candidate"]["id"]
        ),
        "changes": [
            {
                "path": p,
                "before": initial["files"].get(p),
                "after": run["candidate"]["files"].get(p),
            }
            for p in changed
        ],
        "note": "Prepared handoff is not main-project integration or device confirmation",
    }
    destination = Path(
        destination or store.directory / "delivery" / _hash(manifest)
    ).resolve()
    if destination == root or destination.is_relative_to(root):
        raise ValueError("Delivery artifacts must be outside the source workspace")
    destination.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".handoff-", dir=destination.parent))
    try:
        for change in manifest["changes"]:
            if change["after"]:
                raw, mode = _read_bytes(_safe_target(root, change["path"]))
                if hashlib.sha256(raw).hexdigest() != change["after"]["sha256"]:
                    raise ValueError("Source changed during export")
                target = stage / "files" / change["path"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
                target.chmod(mode)
        (stage / "manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, indent=2) + "\n"
        )
        snapshot = capture_snapshot(stage)
        if capture_snapshot(root) != run["candidate"]:
            raise ValueError("Source changed during export")
        if destination.exists():
            if destination.is_symlink() or capture_snapshot(destination) != snapshot:
                raise ValueError(
                    "Existing delivery output differs; choose a new directory"
                )
        else:
            os.replace(stage, destination)
        return {
            "candidate_id": run["candidate"]["id"],
            "directory": str(destination),
            "snapshot": snapshot,
            "integration": run.get("delivery", {}).get("integration", {}),
        }
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def integrate(root, target, run, store, runner):
    """Explicit CLI action only. Keep unrelated target work; reject touched-file drift."""
    ready(run)
    root, target = Path(root).resolve(), Path(target).resolve(strict=True)
    if (
        root == target
        or root.is_relative_to(target)
        or target.is_relative_to(root)
        or Path(store.directory).resolve().is_relative_to(target)
    ):
        raise ValueError("Integration target must be a separate project root")
    for group in gates(run):
        if group["pending"] and (
            group["kind"] == "desktop"
            or not (
                run.get("device_checks_deferred")
                and run.get("device_deferred_candidate_id") == run["candidate"]["id"]
            )
        ):
            raise ValueError(
                "Confirm desktop checks and explicitly defer device checks before integration"
            )
    package = export_handoff(root, run, store)
    directory = Path(package["directory"])
    manifest = json.loads((directory / "manifest.json").read_text())
    operation = (
        f"{run['run_id']}/integration/{run['candidate']['id']}/{_hash(str(target))}"
    )
    with workspace_lease(target):
        effect = store.get_effect(operation)
        expected = (
            {
                "id": effect["payload"]["snapshot_id"],
                "files": effect["payload"]["before_files"],
            }
            if effect
            else capture_snapshot(target)
        )
        changes = []
        for item in manifest["changes"]:
            path = validate_path(item["path"])
            if not effect and expected["files"].get(path) != item["before"]:
                raise ValueError(f"Integration target preimage differs: {path}")
            raw = (directory / "files" / path).read_bytes() if item["after"] else None
            if (
                raw is not None
                and hashlib.sha256(raw).hexdigest() != item["after"]["sha256"]
            ):
                raise ValueError("Delivery artifact drift")
            changes.append(
                {
                    "path": path,
                    "content": raw.decode("utf-8") if raw is not None else None,
                }
            )
        if capture_snapshot(root) != run["candidate"]:
            raise ValueError("Source candidate changed before integration")
        run.setdefault("history", []).append(
            {
                "integration_attempt": {
                    "target": str(target),
                    "candidate_id": run["candidate"]["id"],
                    "operation": operation,
                }
            }
        )
        package["integration"] = {
            "status": "applying",
            "candidate_id": run["candidate"]["id"],
            "target": str(target),
            "operation": operation,
            "owner": "developer",
        }
        run["delivery"] = package
        store.save(run)
        after = apply_changes(
            target, changes, [c["path"] for c in changes], expected, store, operation
        )
        package["integration"].update(
            status="applied_pending_verification", target_snapshot=after, results=[]
        )
        store.save(run)
        results = []
        for spec in run["verification_results"]:
            started = time.perf_counter()
            try:
                code, stdout, stderr = runner(
                    spec["argv"],
                    target,
                    timeout_seconds=run["verification"]["timeout_seconds"],
                )
            except (OSError, subprocess.SubprocessError) as exc:
                code, stdout, stderr = 127, "", f"{type(exc).__name__}: {exc}"
            results.append(
                {
                    "argv": spec["argv"],
                    "exit_code": code,
                    "elapsed_seconds": time.perf_counter() - started,
                    "stdout": stdout,
                    "stderr": stderr,
                }
            )
            package["integration"]["results"] = list(results)
            store.save(run)
        fresh = capture_snapshot(target) == after
        status = (
            "verified"
            if fresh and all(x["exit_code"] == 0 for x in results)
            else "verification_failed"
        )
        package["integration"] = {
            "status": status,
            "candidate_id": run["candidate"]["id"],
            "target": str(target),
            "target_snapshot": after,
            "results": results,
            "owner": "developer",
            "device_validation": "separate, pending unless explicitly confirmed",
        }
        run["delivery"] = package
        store.save(run)
        return package
