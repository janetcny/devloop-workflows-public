"""Handoffs and explicit integration preserve source approval and target work."""

import copy
from pathlib import Path

import pytest

from architech_pipeline import delivery
from architech_pipeline.evidence import capture_snapshot
from architech_pipeline.persistence import RunStore


def prepared(tmp_path):
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    for root in [source, target]:
        (root / "app.py").write_text("old\n")
        (root / "remove.py").write_text("delete me\n")
    initial = capture_snapshot(source)
    (source / "app.py").write_text("new\n")
    (source / "new.py").write_text("added\n")
    (source / "remove.py").unlink()
    (target / "notes.txt").write_text("user work\n")
    candidate = capture_snapshot(source)
    run = {
        "run_id": "delivery-run",
        "root": str(source),
        "pipeline_status": "completed",
        "final_pass": True,
        "plan_digest": "approved",
        "approval": {
            "source": "developer",
            "plan_digest": "approved",
            "candidate_id": initial["id"],
        },
        "initial_candidate": initial,
        "candidate": candidate,
        "tasks": [
            {
                "id": "T1",
                "title": "Changes",
                "status": "completed",
                "allowed_paths": ["app.py", "new.py", "remove.py"],
                "checks": [["feature-check"]],
            }
        ],
        "verification": {"commands": [["project-check"]], "timeout_seconds": 10},
        "verification_results": [
            {"argv": [c], "outcome": "passed", "candidate_id": candidate["id"]}
            for c in ["project-check", "feature-check"]
        ],
        "reviews": [
            {"role": r, "passed": True, "candidate_id": candidate["id"]}
            for r in ["code_reviewer", "acceptance_reviewer"]
        ],
        "manual_checks": [],
        "manual_results": [],
    }
    store = RunStore(tmp_path / "run")
    store.save(run)
    return source, target, run, store


def success(*args, **kwargs):
    return 0, "passed", ""


def test_handoff_is_not_integration_and_export_is_idempotent(tmp_path):
    source, target, run, store = prepared(tmp_path)
    before = capture_snapshot(target)
    with store.lease():
        package = delivery.export_handoff(source, run, store)
        assert delivery.export_handoff(source, run, store) == package
    assert capture_snapshot(target) == before
    assert (Path(package["directory"]) / "files/app.py").read_text() == "new\n"
    assert not (Path(package["directory"]) / "files/remove.py").exists()
    run["delivery"] = package
    status = delivery.delivery_status(run)
    assert status["handoff"]["status"] == "prepared"
    assert status["integration"]["status"] == "not_requested"
    assert not status["fully_delivered"]


@pytest.mark.parametrize(
    "tamper", ["approval", "review", "test", "stale", "scope", "source"]
)
def test_export_rejects_unverified_or_unapproved_source(tmp_path, tamper):
    source, _, run, store = prepared(tmp_path)
    if tamper == "approval":
        run["approval"] = None
    elif tamper == "review":
        run["reviews"][0]["passed"] = False
    elif tamper == "test":
        run["verification_results"][0]["outcome"] = "failed"
    elif tamper == "stale":
        run["verification_results"][0]["candidate_id"] = "stale"
    elif tamper == "scope":
        run["tasks"][0]["allowed_paths"] = []
    else:
        (source / "app.py").write_text("drift")
    with pytest.raises(ValueError):
        delivery.export_handoff(source, run, store)
    assert not (store.directory / "delivery").exists()


def test_integration_preserves_unrelated_work_and_verifies_in_target(tmp_path):
    source, target, run, store = prepared(tmp_path)
    approval = copy.deepcopy(run["approval"])
    calls = []

    def runner(argv, cwd, **kwargs):
        assert cwd == target
        calls.append(argv)
        return success()

    with store.lease():
        package = delivery.integrate(source, target, run, store, runner)
    assert package["integration"]["status"] == "verified"
    assert (target / "app.py").read_text() == "new\n"
    assert (target / "new.py").read_text() == "added\n"
    assert not (target / "remove.py").exists()
    assert (target / "notes.txt").read_text() == "user work\n"
    assert calls == [["project-check"], ["feature-check"]]
    assert run["approval"] == approval


def test_touched_target_drift_is_rejected_before_any_write(tmp_path):
    source, target, run, store = prepared(tmp_path)
    (target / "app.py").write_text("user changed this\n")
    before = capture_snapshot(target)
    with store.lease(), pytest.raises(ValueError, match="preimage"):
        delivery.integrate(source, target, run, store, success)
    assert capture_snapshot(target) == before
    assert not store.has_effects()


def test_integration_replays_interrupted_effect_without_overwriting_user_work(
    tmp_path, monkeypatch
):
    source, target, run, store = prepared(tmp_path)
    original = delivery.apply_changes

    def crash(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("Lost process after integration")

    with store.lease():
        monkeypatch.setattr(delivery, "apply_changes", crash)
        with pytest.raises(RuntimeError):
            delivery.integrate(source, target, run, store, success)
        monkeypatch.setattr(delivery, "apply_changes", original)
        package = delivery.integrate(source, target, run, store, success)
    assert package["integration"]["status"] == "verified"
    assert (target / "notes.txt").read_text() == "user work\n"


def test_target_test_failure_is_not_verified_delivery(tmp_path):
    source, target, run, store = prepared(tmp_path)
    with store.lease():
        result = delivery.integrate(
            source, target, run, store, lambda *a, **k: (1, "", "Target failure")
        )
    assert result["integration"]["status"] == "verification_failed"


def test_desktop_confirmation_and_candidate_bound_device_deferral_are_required(
    tmp_path,
):
    source, target, run, store = prepared(tmp_path)
    run["manual_checks"] = ["Review screenshots", "Confirm on device"]
    with store.lease():
        with pytest.raises(ValueError, match="desktop"):
            delivery.integrate(source, target, run, store, success)
        run["manual_results"] = [
            {
                "check": "Review screenshots",
                "outcome": "passed",
                "candidate_id": run["candidate"]["id"],
            }
        ]
        run["device_checks_deferred"] = True
        run["device_deferred_candidate_id"] = "old"
        with pytest.raises(ValueError):
            delivery.integrate(source, target, run, store, success)
        run["device_deferred_candidate_id"] = run["candidate"]["id"]
        package = delivery.integrate(source, target, run, store, success)
    run["delivery"] = package
    assert delivery.delivery_status(run)["device_validation"]["status"] == "deferred"
    assert not delivery.delivery_status(run)["fully_delivered"]
    # A pre-integration device confirmation cannot certify the target snapshot.
    run["manual_results"].append(
        {
            "check": "Confirm on device",
            "outcome": "passed",
            "candidate_id": run["candidate"]["id"],
        }
    )
    assert delivery.gates(run)[1]["pending"]
    run["manual_results"][-1]["target_snapshot_id"] = package["integration"][
        "target_snapshot"
    ]["id"]
    assert delivery.delivery_status(run)["fully_delivered"]


def test_reporting_cli_is_read_only_and_failed_delivery_does_not_block_source(
    tmp_path, capsys
):
    from architech_pipeline.cli import main

    _source, target, _run, store = prepared(tmp_path)
    before = copy.deepcopy(store.load())
    assert main(["--assurance", str(store.directory)]) == 0
    report = __import__("json").loads(capsys.readouterr().out)
    assert report["delivery"]["implementation"]["status"] == "completed"
    assert not report["delivery"]["fully_delivered"]
    assert store.load() == before
    assert (
        main(
            [
                "--export-handoff",
                str(store.directory),
                "--output-dir",
                str(tmp_path / "package"),
            ]
        )
        == 0
    )
    after = store.load()
    assert after["approval"] == before["approval"]
    assert after["pipeline_status"] == "completed"
    # An older coordinator can be inspected/exported but not silently integrated.
    assert (
        main(["--integrate-handoff", str(store.directory), "--target", str(target)])
        == 1
    )
    assert store.load()["pipeline_status"] == "completed"
    assert (target / "app.py").read_text() == "old\n"
