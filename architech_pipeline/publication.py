"""Candidate-bound draft publication with conservative crash reconciliation.

The coordinator must hold the run lease. Ambiguous effects are never replayed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .evidence import capture_snapshot, snapshot_diff
from .tracker import validate_path


class PublicationBlocked(RuntimeError):
    """Publication needs reconciliation; user work and remote history are preserved."""


def publish(root: Path, run: dict, store, runner) -> str:
    root = Path(root).resolve(strict=True)
    publication = run.get("publication") or {}
    candidate = run.get("candidate", {})
    initial = publication.get("initial_snapshot", run.get("initial_candidate", {}))
    branch, base = publication.get("branch"), publication.get("initial_head")
    original_branch = publication.get("initial_branch")
    if (
        run.get("pipeline_status") != "completed"
        or run.get("error_log")
        or not run.get("tasks")
        or any(task.get("status") != "completed" for task in run["tasks"])
        or not base
        or not branch
        or not original_branch
        or not candidate.get("id")
        or not initial.get("id")
    ):
        raise PublicationBlocked(
            "Publication requires completed work and clean-start metadata"
        )
    if not run.get("verification_results") or any(
        result.get("outcome") not in {"passed", "accepted_baseline"}
        or result.get("candidate_id") != candidate["id"]
        for result in run["verification_results"]
    ):
        raise PublicationBlocked("Automated verification is missing or failing")
    if not run.get("reviews") or any(
        review.get("passed") is not True
        or review.get("candidate_id") != candidate["id"]
        for review in run["reviews"]
    ):
        raise PublicationBlocked("Independent review is missing, stale, or failing")
    for check in run.get("manual_checks", []):
        if not any(
            result.get("check") == check
            and result.get("outcome") == "passed"
            and result.get("candidate_id") == candidate["id"]
            for result in run.get("manual_results", [])
        ):
            raise PublicationBlocked(f"Manual verification is pending: {check}")
    allowed = {
        validate_path(path) for task in run["tasks"] for path in task["allowed_paths"]
    }
    changed = snapshot_diff(initial, candidate)
    if not changed or not set(changed) <= allowed:
        raise PublicationBlocked(
            "Candidate is empty or contains unapproved file changes"
        )
    if Path(store.directory).resolve().is_relative_to(root):
        raise PublicationBlocked("Publication journal must be outside the workspace")
    run_id = run.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        raise PublicationBlocked("Publication requires a durable run identity")
    prefix = f"{run_id}:publish:"

    def command(argv):
        try:
            code, stdout, stderr = runner(argv, root)
        except Exception as exc:
            raise PublicationBlocked(
                f"Command outcome is uncertain: {argv[:2]}"
            ) from exc
        if code:
            raise PublicationBlocked(
                f"Command failed ({code}): {argv[:2]}\n{stderr}\n{stdout}"
            )
        return stdout

    def fresh():
        if capture_snapshot(root) != candidate:
            raise PublicationBlocked("Verified candidate drifted; rerun verification")

    def head():
        return command(["git", "rev-parse", "HEAD"]).strip()

    def current_branch():
        return command(["git", "symbolic-ref", "--short", "HEAD"]).strip()

    def effect(name, payload):
        identifier = prefix + name
        old = store.get_effect(identifier)
        if old and old["payload"] != payload:
            raise PublicationBlocked(f"Publication intent changed: {name}")
        return identifier, old

    def names(argv):
        return {name for name in command(argv).split("\0") if name}

    def index_matches():
        actual = names(
            ["git", "diff", "--cached", "--name-only", "--no-renames", "-z", base, "--"]
        )
        if actual != set(changed):
            raise PublicationBlocked("Index contains missing or unrelated changes")
        for relative in changed:
            data = command(["git", "ls-files", "--stage", "-z", "--", relative])
            identity = candidate["files"].get(relative)
            if identity is None:
                if data:
                    raise PublicationBlocked(
                        f"Deleted candidate is still staged: {relative}"
                    )
                continue
            entries = [item for item in data.split("\0") if item]
            if len(entries) != 1:
                raise PublicationBlocked(f"Unmerged or missing index entry: {relative}")
            metadata, indexed_path = entries[0].split("\t", 1)
            mode, blob, stage = metadata.split()
            expected_mode = "100755" if identity["mode"] & 0o111 else "100644"
            if indexed_path != relative or stage != "0" or mode != expected_mode:
                raise PublicationBlocked(f"Unexpected staged file mode: {relative}")
            actual_blob = command(
                ["git", "hash-object", "--no-filters", "--", relative]
            ).strip()
            if actual_blob != blob:
                raise PublicationBlocked(
                    f"Staged contents differ from candidate: {relative}"
                )
        fresh()
        return command(["git", "write-tree"]).strip()

    fresh()
    if command(["git", "rev-parse", "--show-toplevel"]).strip() != str(root):
        raise PublicationBlocked("Workspace must be the Git repository root")
    command(["git", "check-ref-format", "--branch", branch])
    if branch == original_branch:
        raise PublicationBlocked("Publication must use a new branch")
    remote = command(["git", "remote", "get-url", "origin"]).strip()
    context = {
        "run_id": run_id,
        "candidate_id": candidate["id"],
        "branch": branch,
        "base": base,
        "remote": remote,
    }
    branch_id, branch_effect = effect("branch", context)
    commit_effect = store.get_effect(prefix + "commit")
    if branch_effect is None:
        if head() != base or current_branch() != original_branch:
            raise PublicationBlocked("Initial branch or HEAD changed")
        if names(["git", "diff", "--cached", "--name-only", "-z", "--"]):
            raise PublicationBlocked("Index was changed outside this run")
        actual = names(
            ["git", "diff", "--name-only", "--no-renames", "-z", "HEAD", "--"]
        )
        actual |= names(["git", "ls-files", "--others", "--exclude-standard", "-z"])
        if actual != set(changed):
            raise PublicationBlocked("Git changes differ from approved candidate paths")
        code, _, _ = runner(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], root
        )
        if code != 1:
            raise PublicationBlocked("Target branch exists or cannot be checked")
        store.begin_effect(branch_id, context)
        command(["git", "switch", "-c", branch, base])
    if current_branch() != branch:
        raise PublicationBlocked(
            "Publication branch is not checked out; reconcile manually"
        )
    if head() != base and commit_effect is None:
        raise PublicationBlocked("Unexpected commit on publication branch")
    if not branch_effect or branch_effect["receipt"] is None:
        store.finish_effect(branch_id, {"branch": branch, "base": base})

    stage_payload = {**context, "paths": changed}
    stage_id, stage_effect = effect("stage", stage_payload)
    if not stage_effect:
        if names(["git", "diff", "--cached", "--name-only", "-z", "--"]):
            raise PublicationBlocked("Unjournaled staged changes detected")
        fresh()
        store.begin_effect(stage_id, stage_payload)
        command(["git", "add", "--", *changed])
    tree = index_matches()
    if stage_effect and stage_effect["receipt"] is not None:
        if stage_effect["receipt"] != {"tree": tree}:
            raise PublicationBlocked("Staged tree changed after recorded staging")
    else:
        store.finish_effect(stage_id, {"tree": tree})

    message = f"Devloop: {run.get('task', 'approved implementation').splitlines()[0][:100]}\n\nDevloop-Run: {run_id}\nDevloop-Candidate: {candidate['id']}"
    commit_payload = {**context, "tree": tree, "message": message}
    commit_id, commit_effect = effect("commit", commit_payload)
    if not commit_effect:
        if head() != base:
            raise PublicationBlocked("HEAD changed before commit")
        store.begin_effect(commit_id, commit_payload)
        command(["git", "commit", "-m", message])
    committed = head()
    if committed == base:
        raise PublicationBlocked("Commit outcome unresolved; no automatic retry")
    parent_line = (
        command(["git", "rev-list", "--parents", "-n", "1", "HEAD"]).strip().split()
    )
    commit_tree = command(["git", "rev-parse", "HEAD^{tree}"]).strip()
    recorded_message = command(["git", "show", "-s", "--format=%B", "HEAD"]).strip()
    if (
        parent_line != [committed, base]
        or commit_tree != tree
        or recorded_message != message
    ):
        raise PublicationBlocked("Commit does not match journaled verified candidate")
    fresh()
    if names(["git", "diff", "--name-only", "-z", "HEAD", "--"]):
        raise PublicationBlocked("Commit hooks changed tracked content or index")
    commit_receipt = {"head": committed, "tree": tree}
    if commit_effect and commit_effect["receipt"] is not None:
        if commit_effect["receipt"] != commit_receipt:
            raise PublicationBlocked("Recorded commit changed")
    else:
        store.finish_effect(commit_id, commit_receipt)

    def guard_committed():
        fresh()
        if current_branch() != branch or head() != committed:
            raise PublicationBlocked("Publication branch or HEAD changed")
        if command(["git", "remote", "get-url", "origin"]).strip() != remote:
            raise PublicationBlocked("Publication remote changed")
        if command(["git", "write-tree"]).strip() != tree:
            raise PublicationBlocked("Publication index changed")

    def remote_head():
        lines = (
            command(["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"])
            .strip()
            .splitlines()
        )
        if not lines:
            return None
        if len(lines) != 1 or len(lines[0].split()) != 2:
            raise PublicationBlocked("Remote branch query is ambiguous")
        sha, ref = lines[0].split()
        if ref != f"refs/heads/{branch}":
            raise PublicationBlocked("Unexpected remote branch")
        return sha

    guard_committed()
    push_payload = {**context, "head": committed}
    push_id, push_effect = effect("push", push_payload)
    observed = remote_head()
    if observed not in {None, committed}:
        raise PublicationBlocked("Remote branch has conflicting changes; no force push")
    if push_effect and push_effect["receipt"] not in (None, {"head": committed}):
        raise PublicationBlocked("Recorded push does not match verified commit")
    if push_effect and observed != committed:
        raise PublicationBlocked("Push outcome unresolved; reconcile remote manually")
    if not push_effect:
        fresh()
        store.begin_effect(push_id, push_payload)
        if observed is None:
            command(
                [
                    "git",
                    "push",
                    "--set-upstream",
                    "origin",
                    f"{committed}:refs/heads/{branch}",
                ]
            )
        if remote_head() != committed:
            raise PublicationBlocked("Push could not be verified")
    if not push_effect or push_effect["receipt"] is None:
        store.finish_effect(push_id, {"head": committed})

    def existing_pr():
        text = command(
            [
                "gh",
                "pr",
                "list",
                "--head",
                branch,
                "--state",
                "open",
                "--json",
                "url,headRefOid",
            ]
        )
        try:
            records = json.loads(text)
        except ValueError as exc:
            raise PublicationBlocked("Invalid PR query result") from exc
        if not isinstance(records, list) or len(records) > 1:
            raise PublicationBlocked("PR query is ambiguous")
        if not records:
            return None
        record = records[0]
        if record.get("headRefOid") != committed or not re.fullmatch(
            r"https://[^\s]+", record.get("url", "")
        ):
            raise PublicationBlocked("Existing PR does not match verified commit")
        return record["url"]

    guard_committed()
    pr_payload = {**context, "head": committed}
    pr_id, pr_effect = effect("pr", pr_payload)
    url = existing_pr()
    if pr_effect and pr_effect["receipt"] is not None:
        if not url or pr_effect["receipt"] != {"url": url, "head": committed}:
            raise PublicationBlocked("Recorded PR changed or is no longer open")
        guard_committed()
        return url
    if pr_effect and not url:
        raise PublicationBlocked(
            "PR creation outcome unresolved; do not create a duplicate"
        )
    if not pr_effect:
        fresh()
        store.begin_effect(pr_id, pr_payload)
        if not url:
            body = Path(store.directory) / "pull-request-body.md"
            body.write_text(
                run.get("architecture_plan", "")
                + "\n\n## Verification\n\n```json\n"
                + json.dumps(
                    {
                        "checks": run["verification_results"],
                        "reviews": run["reviews"],
                        "manual": run.get("manual_results", []),
                    },
                    indent=2,
                )
                + "\n```\n",
                encoding="utf-8",
            )
            command(
                [
                    "gh",
                    "pr",
                    "create",
                    "--draft",
                    "--head",
                    branch,
                    "--title",
                    message.splitlines()[0],
                    "--body-file",
                    str(body),
                ]
            )
            url = existing_pr()
        if not url:
            raise PublicationBlocked("Created PR could not be verified")
    guard_committed()
    if remote_head() != committed:
        raise PublicationBlocked("Remote changed during PR creation")
    store.finish_effect(pr_id, {"url": url, "head": committed})
    return url
