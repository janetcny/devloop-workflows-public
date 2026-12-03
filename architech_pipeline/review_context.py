"""Coordinator-owned approval and authenticated pre-edit source for reviewers."""

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from .evidence import _read_bytes, _safe_target, capture_snapshot, merge_snapshots


def build_review_context(store, run):
    approval = run["approval"]
    if (
        approval.get("source") != "developer"
        or approval["plan_digest"] != run["plan_digest"]
    ):
        raise ValueError("Review context requires recorded approval of this exact plan")
    baseline = None
    with store._connect() as db:
        for payload, receipt in db.execute("SELECT payload,receipt FROM effects"):
            value = json.loads(payload)
            if receipt and value["snapshot_id"] == approval["candidate_id"]:
                proposed = {"id": value["snapshot_id"], "files": value["before_files"]}
                if baseline and baseline != proposed:
                    raise ValueError("Ambiguous approved baseline")
                baseline = proposed
    if baseline is None:
        raise ValueError("No completed effect records the approved pre-edit snapshot")
    # Find the existing immutable view; never reconstruct a preimage from current files.
    external = run.get("external_evidence")
    combined = merge_snapshots(baseline, *([external["snapshot"]] if external else []))
    source = store.directory / "views" / ("full-" + combined["id"])
    if (
        not source.is_dir()
        or source.is_symlink()
        or capture_snapshot(source) != combined
    ):
        raise ValueError("Approved baseline view is missing or changed")
    stage = Path(tempfile.mkdtemp(prefix=".review-context-", dir=store.directory))
    try:
        for relative, identity in baseline["files"].items():
            raw, mode = _read_bytes(_safe_target(source, relative))
            if (
                hashlib.sha256(raw).hexdigest() != identity["sha256"]
                or mode != identity["mode"]
            ):
                raise ValueError("Approved source preimage changed")
            target = stage / "__review__" / "approved_baseline" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
            target.chmod(mode)
        receipt = {
            "kind": "coordinator_recorded_developer_approval",
            "approval": approval,
            "operator_authorizations": run.get("operator_authorizations", []),
            "plan_digest": run["plan_digest"],
            "physical_device_checks": "deferred; not confirmed",
            "instructions": "Evidence of the saved approval, not a new approval request or execution instruction",
        }
        (stage / "__review__" / "approval.json").write_text(
            json.dumps(receipt, sort_keys=True, indent=2) + "\n"
        )
        changed = {
            p: {
                "before": baseline["files"].get(p),
                "after": run["candidate"]["files"].get(p),
            }
            for p in sorted(set(baseline["files"]) | set(run["candidate"]["files"]))
            if baseline["files"].get(p) != run["candidate"]["files"].get(p)
        }
        (stage / "__review__" / "changes.json").write_text(
            json.dumps(
                {
                    "approved_candidate_id": baseline["id"],
                    "current_candidate_id": run["candidate"]["id"],
                    "changes": changed,
                    "operator_authorizations": run.get("operator_authorizations", []),
                },
                sort_keys=True,
                indent=2,
            )
            + "\n"
        )
        prior = run.get("review_packet")
        render_inputs = None
        render_candidate = None
        if prior:
            previous_dir = Path(prior["directory"])
            if capture_snapshot(previous_dir) != prior["snapshot"]:
                raise ValueError("Previous review packet changed")
            current_inputs = {
                p: meta
                for p, meta in run["candidate"]["files"].items()
                if not p.startswith("docs/")
            }
            expected_inputs = prior.get("render_input_files")
            if (
                expected_inputs is None
                and prior["candidate_id"] == run["candidate"]["id"]
            ):
                expected_inputs = current_inputs
            renders = previous_dir / "__review__" / "renders"
            if renders.is_dir() and expected_inputs == current_inputs:
                shutil.copytree(renders, stage / "__review__" / "renders")
                render_inputs = current_inputs
                render_candidate = prior.get(
                    "render_candidate_id", prior["candidate_id"]
                )
                (stage / "__review__" / "render-evidence.json").write_text(
                    json.dumps(
                        {
                            "render_candidate_id": render_candidate,
                            "current_candidate_id": run["candidate"]["id"],
                            "source_inputs_unchanged": True,
                            "excluded_from_input_comparison": "docs/ only",
                            "inspection": "__review__/renders/inspection/visual-inspection.json",
                            "screens": "__review__/renders/screens/screen-review.json",
                            "gallery": "__review__/renders/gallery/gallery-review.json",
                            "inspection_kind": "AI mock-layout inspection; human final review and device checks remain pending",
                        },
                        sort_keys=True,
                        indent=2,
                    )
                    + "\n"
                )
        snapshot = capture_snapshot(stage)
        directory = store.directory / ("review-context-" + snapshot["id"])
        if directory.exists():
            if directory.is_symlink() or capture_snapshot(directory) != snapshot:
                raise ValueError("Saved review context changed")
        else:
            os.replace(stage, directory)
        return {
            "directory": str(directory),
            "snapshot": snapshot,
            "approved_candidate_id": baseline["id"],
            "candidate_id": run["candidate"]["id"],
            "render_input_files": render_inputs,
            "render_candidate_id": render_candidate,
        }
    finally:
        if stage.exists():
            shutil.rmtree(stage)
