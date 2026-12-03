"""Approved evidence producers, with durable dispatch and candidate-bound outputs."""

import json
import time
from pathlib import Path

from .evidence import capture_snapshot
from .performance import environment_identity
from .tracker import validate_path


def validate_producers(entries):
    if not isinstance(entries, list):
        raise TypeError("artifact_producers must be a list")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"argv", "outputs", "scope"}:
            raise ValueError("Artifact producers require argv, outputs and scope")
        for field in ("argv", "outputs", "scope"):
            if (
                not isinstance(entry[field], list)
                or not entry[field]
                or any(
                    not isinstance(s, str) or not s.strip() or "\x00" in s
                    for s in entry[field]
                )
            ):
                raise ValueError("Artifact fields require nonempty string lists")
        if not any("{artifact_dir}" in arg for arg in entry["argv"]):
            raise ValueError("Artifact argv must explicitly use {artifact_dir}")
        for output in entry["outputs"]:
            validate_path(output)
            if output == "receipt.json":
                raise ValueError("receipt.json is reserved for coordinator provenance")
    return entries


def produce(coordinator, run):
    """Return evidence directories, or block on a failed/uncertain production.

    Replaying a pending external command could repeat effects. Keep it pending
    for explicit reconciliation; completed outputs are reused only if unchanged.
    """
    from .graph import digest

    jobs = run.setdefault("artifact_jobs", {})
    packets = []
    for spec in run["verification"].get("artifact_producers", []):
        binding = {
            "candidate_id": run["candidate"]["id"],
            "producer": spec,
            "environment": environment_identity(),
        }
        base = digest(binding)
        attempt = run.get("artifact_retries", {}).get(base, 0)
        key = digest({"base": base, "attempt": attempt}) if attempt else base
        job = jobs.get(key)
        if job:
            if job["status"] != "completed":
                coordinator._pause(
                    run,
                    f"Artifact producer {key} is failed or uncertain; inspect its receipt before retrying",
                    "final_verify" if run.get("final_pass") else "verify",
                )
                return None
            packet = job["packet"]
            if capture_snapshot(Path(packet["directory"])) != packet["snapshot"]:
                raise ValueError("Artifact evidence changed")
            packets.append(packet)
            continue
        directory = coordinator.store.directory / "artifacts" / key
        output_dir = directory / "__artifacts__" / key
        output_dir.mkdir(parents=True, exist_ok=False)
        argv = [arg.replace("{artifact_dir}", str(output_dir)) for arg in spec["argv"]]
        job = jobs[key] = {"status": "pending", "binding": binding, "argv": argv}
        coordinator.store.save(run, export=False)
        started = time.perf_counter()
        code, stdout, stderr = coordinator.runner(
            argv,
            coordinator.root,
            timeout_seconds=run["verification"]["timeout_seconds"],
        )
        result = {
            "argv": argv,
            "exit_code": code,
            "stdout": stdout,
            "stderr": stderr,
            "elapsed_seconds": time.perf_counter() - started,
            "scope": spec["scope"],
            "candidate_id": run["candidate"]["id"],
            "kind": "generated reference; not physical-device verification",
        }
        job["result"] = result
        snapshot = capture_snapshot(directory)
        expected = [f"__artifacts__/{key}/{p}" for p in spec["outputs"]]
        missing = [p for p in expected if p not in snapshot["files"]]
        if code or missing or not coordinator._fresh(run):
            job.update(status="failed", missing_outputs=missing)
            coordinator.store.save(run, export=False)
            coordinator._pause(
                run,
                f"Artifact production failed: {result}; missing outputs: {missing}",
                "final_verify" if run.get("final_pass") else "verify",
            )
            return None
        (output_dir / "receipt.json").write_text(
            json.dumps(result, sort_keys=True, indent=2) + "\n"
        )
        packet = {
            "directory": str(directory),
            "snapshot": capture_snapshot(directory),
            "candidate_id": run["candidate"]["id"],
            "scope": spec["scope"],
        }
        job.update(status="completed", packet=packet)
        coordinator.store.save(run, export=False)
        packets.append(packet)
    return packets


def authorize_retry(coordinator, key):
    """Explicitly authorize one new producer attempt, retaining the old receipt.

    The operator must inspect the previous command's effects before calling.
    Approval, source identity, worker counters and implementation budgets persist.
    """
    from .graph import coordinator_fingerprint, digest

    run = coordinator.store.load()
    config = {"configurable": {"thread_id": run["run_id"]}}
    checkpoint = coordinator.graph.get_state(config).values.get("run", {})
    job = run.get("artifact_jobs", {}).get(key)
    if (
        not job
        or job["status"] not in {"pending", "failed"}
        or run.get("coordinator_fingerprint") != coordinator_fingerprint()
        or run.get("workflow") != coordinator.config.to_dict()
        or run.get("backend") != coordinator.backend
        or run.get("root") != str(coordinator.root)
        or not run.get("approval")
        or run["approval"].get("source") != "developer"
        or run["approval"].get("plan_digest") != run.get("plan_digest")
        or run.get("next") not in {"verify", "final_verify", "developer"}
        or not coordinator._fresh(run)
        or job["binding"]["candidate_id"] != run["candidate"]["id"]
        or job["binding"]["environment"] != environment_identity()
        or job["binding"]["producer"]
        not in run["verification"].get("artifact_producers", [])
    ):
        raise ValueError(
            "Artifact retry requires a current failed/uncertain receipt and unchanged approved inputs"
        )
    for field in (
        "run_id",
        "root",
        "candidate",
        "approval",
        "tasks",
        "worker_calls",
        "repair_count",
    ):
        if checkpoint.get(field) != run.get(field):
            raise ValueError(f"Artifact retry checkpoint differs: {field}")
    base = digest(job["binding"])
    retries = run.setdefault("artifact_retries", {})
    attempt = retries.get(base, 0)
    expected = digest({"base": base, "attempt": attempt}) if attempt else base
    if key != expected or attempt >= 3:
        raise ValueError(
            "Artifact retry is stale or its three explicit retries are exhausted"
        )
    retries[base] = attempt + 1
    run["history"].append({"explicit_artifact_retry": key, "attempt": attempt + 1})
    run.update(
        next="final_verify" if run.get("final_pass") else "verify",
        pipeline_status="verifying",
        error_log="",
    )
    coordinator.graph.update_state(config, {"run": run}, as_node="implement")
    coordinator.store.save(run)
    return run
