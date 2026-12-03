"""Publication routing and crash reconciliation using an entirely local fake Git/gh."""

import hashlib
import json

import pytest

from architech_pipeline.evidence import capture_snapshot
from architech_pipeline.persistence import RunStore
from architech_pipeline.publication import PublicationBlocked, publish


class FakeGit:
    def __init__(self, root):
        self.root = root
        self.head = "a" * 40
        self.base = self.head
        self.branch = "main"
        self.branches = {"main"}
        self.staged = False
        self.committed = False
        self.message = ""
        self.remote = None
        self.pr = None
        self.calls = []
        self.fail_after = None
        self.commit_hook = None
        self.index_extra = False

    def __call__(self, argv, root):
        assert root == self.root
        self.calls.append(argv)
        key = tuple(argv[:2])
        result = self.run(argv)
        if self.fail_after == key:
            self.fail_after = None
            return 124, "", "synthetic timeout after effect"
        return result

    def run(self, argv):
        if argv[:2] == ["git", "rev-parse"]:
            value = {
                "HEAD": self.head,
                "--show-toplevel": str(self.root),
                "HEAD^{tree}": "verified-tree",
            }[argv[2]]
            return 0, value + "\n", ""
        if argv[:2] == ["git", "symbolic-ref"]:
            return 0, self.branch + "\n", ""
        if argv[:2] == ["git", "check-ref-format"]:
            return 0, "", ""
        if argv[:3] == ["git", "remote", "get-url"]:
            return 0, "https://example.test/owner/repo.git\n", ""
        if argv[:2] == ["git", "show-ref"]:
            return (
                (0 if argv[-1].removeprefix("refs/heads/") in self.branches else 1),
                "",
                "",
            )
        if argv[:2] == ["git", "switch"]:
            self.branch = argv[3]
            self.branches.add(self.branch)
            return 0, "", ""
        if argv[:2] == ["git", "diff"]:
            if "--cached" in argv:
                names = "feature.py\0" if self.staged else ""
                if self.index_extra:
                    names += "unrelated.py\0"
                return 0, names, ""
            if "HEAD" in argv:
                return 0, "" if self.committed else "feature.py\0", ""
            raise AssertionError(argv)
        if argv[:2] == ["git", "ls-files"]:
            if "--others" in argv:
                return 0, "", ""
            return 0, f"100644 {self.blob()} 0\tfeature.py\0", ""
        if argv[:2] == ["git", "hash-object"]:
            return 0, self.blob() + "\n", ""
        if argv[:2] == ["git", "add"]:
            assert argv == ["git", "add", "--", "feature.py"]
            self.staged = True
            return 0, "", ""
        if argv[:2] == ["git", "write-tree"]:
            return 0, "verified-tree\n", ""
        if argv[:2] == ["git", "commit"]:
            self.message = argv[3]
            self.head = "b" * 40
            self.committed = True
            if self.commit_hook:
                self.commit_hook()
            return 0, "", ""
        if argv[:2] == ["git", "rev-list"]:
            return 0, self.head + " " + self.base + "\n", ""
        if argv[:2] == ["git", "show"]:
            return 0, self.message + "\n", ""
        if argv[:2] == ["git", "ls-remote"]:
            return (
                0,
                f"{self.remote}\trefs/heads/feature/test\n" if self.remote else "",
                "",
            )
        if argv[:2] == ["git", "push"]:
            assert argv[-1] == self.head + ":refs/heads/feature/test"
            self.remote = self.head
            return 0, "", ""
        if argv[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([self.pr] if self.pr else []), ""
        if argv[:3] == ["gh", "pr", "create"]:
            assert "--draft" in argv
            self.pr = {
                "url": "https://example.test/owner/repo/pull/1",
                "headRefOid": self.head,
            }
            return 0, self.pr["url"], ""
        raise AssertionError(argv)

    def blob(self):
        return hashlib.sha1((self.root / "feature.py").read_bytes()).hexdigest()


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "feature.py").write_text("before\n")
    initial = capture_snapshot(root)
    (root / "feature.py").write_text("after\n")
    candidate = capture_snapshot(root)
    store = RunStore(tmp_path / "run")
    git = FakeGit(root)
    run = {
        "run_id": "test-run",
        "task": "Implement feature",
        "architecture_plan": "Approved plan",
        "pipeline_status": "completed",
        "error_log": "",
        "candidate": candidate,
        "initial_candidate": initial,
        "tasks": [{"status": "completed", "allowed_paths": ["feature.py"]}],
        "verification_results": [
            {"outcome": "passed", "candidate_id": candidate["id"]}
        ],
        "reviews": [{"passed": True, "candidate_id": candidate["id"]}],
        "manual_checks": [],
        "manual_results": [],
        "publication": {
            "branch": "feature/test",
            "initial_branch": "main",
            "initial_head": git.head,
            "initial_snapshot": initial,
        },
    }
    return root, run, store, git


def test_success_exact_staging_and_repeated_publish_is_idempotent(setup):
    root, run, store, git = setup
    assert publish(root, run, store, git).endswith("/pull/1")
    assert publish(root, run, store, git).endswith("/pull/1")
    for operation in ("switch", "add", "commit", "push"):
        assert sum(call[:2] == ["git", operation] for call in git.calls) == 1
    assert sum(call[:3] == ["gh", "pr", "create"] for call in git.calls) == 1
    assert store.get_effect("test-run:publish:pr")["receipt"]["head"] == git.head


@pytest.mark.parametrize(
    "mutation",
    [
        lambda run: run.update(pipeline_status="failed"),
        lambda run: run["tasks"][0].update(status="pending"),
        lambda run: run["verification_results"][0].update(outcome="failed"),
        lambda run: run["reviews"][0].update(candidate_id="old-candidate"),
        lambda run: run.update(manual_checks=["Observe display"]),
        lambda run: run["tasks"][0].update(allowed_paths=["other.py"]),
    ],
)
def test_incomplete_or_unapproved_evidence_prevents_all_commands(setup, mutation):
    root, run, store, git = setup
    mutation(run)
    with pytest.raises(PublicationBlocked):
        publish(root, run, store, git)
    assert git.calls == []


def test_unexpected_workspace_change_prevents_publication(setup):
    root, run, store, git = setup
    (root / "unrelated.py").write_text("user work")
    with pytest.raises(PublicationBlocked, match="drifted"):
        publish(root, run, store, git)
    assert (root / "unrelated.py").read_text() == "user work"
    assert not git.calls


def test_existing_branch_without_journal_is_blocked(setup):
    root, run, store, git = setup
    git.branches.add("feature/test")
    with pytest.raises(PublicationBlocked, match="branch exists"):
        publish(root, run, store, git)
    assert not any(call[:2] == ["git", "switch"] for call in git.calls)


def test_unrelated_index_is_preserved(setup):
    root, run, store, git = setup
    git.index_extra = True
    with pytest.raises(PublicationBlocked, match="Index was changed"):
        publish(root, run, store, git)
    assert not any(call[:2] == ["git", "add"] for call in git.calls)


@pytest.mark.parametrize("operation", ["switch", "add", "commit", "push"])
def test_timeout_after_git_effect_reconciles_without_repeating_effect(setup, operation):
    root, run, store, git = setup
    git.fail_after = ("git", operation)
    with pytest.raises(PublicationBlocked, match="Command failed"):
        publish(root, run, store, git)
    assert publish(root, run, store, git).endswith("/pull/1")
    assert sum(call[:2] == ["git", operation] for call in git.calls) == 1


def test_pr_creation_timeout_reconciles_existing_pr(setup):
    root, run, store, git = setup
    original = git.run

    def timeout(argv):
        result = original(argv)
        if argv[:3] == ["gh", "pr", "create"]:
            return 124, "", "timeout after creation"
        return result

    git.run = timeout
    with pytest.raises(PublicationBlocked):
        publish(root, run, store, git)
    assert publish(root, run, store, git).endswith("/pull/1")
    assert sum(call[:3] == ["gh", "pr", "create"] for call in git.calls) == 1


def test_commit_hook_edit_invalidates_evidence_and_never_pushes(setup):
    root, run, store, git = setup
    git.commit_hook = lambda: (root / "feature.py").write_text("hook edit")
    with pytest.raises(PublicationBlocked, match="drifted"):
        publish(root, run, store, git)
    assert not any(call[:2] == ["git", "push"] for call in git.calls)


def test_remote_conflict_never_force_pushes(setup):
    root, run, store, git = setup
    git.remote = "c" * 40
    with pytest.raises(PublicationBlocked, match="conflicting changes"):
        publish(root, run, store, git)
    assert not any(call[:2] == ["git", "push"] for call in git.calls)


def test_uncertain_commit_with_no_proven_effect_is_not_retried(setup):
    root, run, store, git = setup
    original = git.run

    def no_commit(argv):
        return (124, "", "timeout") if argv[:2] == ["git", "commit"] else original(argv)

    git.run = no_commit
    with pytest.raises(PublicationBlocked):
        publish(root, run, store, git)
    with pytest.raises(PublicationBlocked, match="no automatic retry"):
        publish(root, run, store, git)
    assert sum(call[:2] == ["git", "commit"] for call in git.calls) == 1


def test_wrong_commit_existing_pr_is_not_adopted(setup):
    root, run, store, git = setup
    git.pr = {"url": "https://example.test/owner/repo/pull/2", "headRefOid": "c" * 40}
    with pytest.raises(PublicationBlocked, match="does not match"):
        publish(root, run, store, git)
    assert not any(call[:3] == ["gh", "pr", "create"] for call in git.calls)


def test_completed_manual_check_must_match_candidate(setup):
    root, run, store, git = setup
    run["manual_checks"] = ["Device"]
    run["manual_results"] = [
        {"check": "Device", "outcome": "passed", "candidate_id": "old"}
    ]
    with pytest.raises(PublicationBlocked, match="Manual verification"):
        publish(root, run, store, git)
    run["manual_results"][0]["candidate_id"] = run["candidate"]["id"]
    assert publish(root, run, store, git).endswith("/pull/1")


def test_pending_push_without_remote_receipt_is_not_retried(setup):
    root, run, store, git = setup
    original = git.run

    def failed_push(argv):
        if argv[:2] == ["git", "push"]:
            return 124, "", "uncertain push"
        return original(argv)

    git.run = failed_push
    with pytest.raises(PublicationBlocked):
        publish(root, run, store, git)
    with pytest.raises(PublicationBlocked, match="Push outcome unresolved"):
        publish(root, run, store, git)
    assert sum(call[:2] == ["git", "push"] for call in git.calls) == 1


def test_pending_pr_without_remote_receipt_is_not_retried(setup):
    root, run, store, git = setup
    original = git.run

    def failed_pr(argv):
        if argv[:3] == ["gh", "pr", "create"]:
            return 124, "", "uncertain create"
        return original(argv)

    git.run = failed_pr
    with pytest.raises(PublicationBlocked):
        publish(root, run, store, git)
    with pytest.raises(PublicationBlocked, match="do not create a duplicate"):
        publish(root, run, store, git)
    assert sum(call[:3] == ["gh", "pr", "create"] for call in git.calls) == 1


def test_real_local_git_stages_exact_files_without_network(setup):
    import subprocess

    root, run, store, _ = setup

    def local(argv):
        result = subprocess.run(
            argv, cwd=root, text=True, capture_output=True, check=False
        )
        return result.returncode, result.stdout, result.stderr

    (root / "feature.py").write_text("before\n")
    for command in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.name", "Devloop Test"],
        ["git", "config", "user.email", "devloop@example.test"],
        ["git", "config", "commit.gpgsign", "false"],
        ["git", "config", "core.autocrlf", "false"],
        ["git", "add", "--", "feature.py"],
        ["git", "commit", "-m", "Initial"],
        ["git", "remote", "add", "origin", "https://example.test/owner/repo.git"],
    ):
        assert local(command)[0] == 0
    run["publication"]["initial_head"] = local(["git", "rev-parse", "HEAD"])[1].strip()
    (root / "feature.py").write_text("after\n")
    remote = None
    pull_request = None

    def runner(argv, actual_root):
        nonlocal remote, pull_request
        assert actual_root == root
        if argv[:2] == ["git", "ls-remote"]:
            return 0, f"{remote}\trefs/heads/feature/test\n" if remote else "", ""
        if argv[:2] == ["git", "push"]:
            remote = local(["git", "rev-parse", "HEAD"])[1].strip()
            return 0, "", ""
        if argv[:3] == ["gh", "pr", "list"]:
            return 0, json.dumps([pull_request] if pull_request else []), ""
        if argv[:3] == ["gh", "pr", "create"]:
            pull_request = {
                "url": "https://example.test/owner/repo/pull/1",
                "headRefOid": remote,
            }
            return 0, pull_request["url"], ""
        return local(argv)

    assert publish(root, run, store, runner).endswith("/pull/1")
    assert local(["git", "status", "--porcelain"])[1] == ""
    assert local(["git", "show", "HEAD:feature.py"])[1] == "after\n"
    assert publish(root, run, store, runner).endswith("/pull/1")
