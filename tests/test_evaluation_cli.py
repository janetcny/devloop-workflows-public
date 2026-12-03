"""Actual offline entrypoint, bounded imports and inert evidence tests."""

import builtins
import copy
import hashlib
import importlib
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from tools import devloop_evaluation as adapter

ROOT = Path(__file__).resolve().parents[1]


def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reference(path, value, pointer="", report=False):
    result = {"path": path.name, "raw_file_sha256": write_json(path, value)}
    if pointer:
        result["pointer"] = pointer
    if report:
        result["report_sha256"] = adapter.canonical_digest(adapter.select_pointer(value, pointer))
    return result


def suite(tmp_path):
    contract = {"schema_version": 1, "contract_id": "checks", "requirements": [
        {"id": "check", "predicate": "check_pass", "argv": ["pytest"]},
    ]}
    manifest = {
        "schema_version": 1, "suite_id": "offline", "suite_version": "1",
        "contracts": {"checks": contract},
        "scenarios": [{"scenario_id": "normal", "category": "normal", "split": "held_out",
                       "contract_id": "checks"}],
        "attempts": [], "expectations": [],
        "comparison": {"baseline": {"workflow": "linear", "variant": "baseline"},
                       "candidate": {"workflow": "tracked", "variant": "candidate"}},
        "regression": [{"metric": "success_rate", "statistic": "rate", "scope": "overall",
                        "direction": "higher_better", "mode": "absolute",
                        "maximum_regression": 0, "minimum_pairs": 1}],
    }
    for identity, workflow, variant in (("b", "linear", "baseline"), ("c", "tracked", "candidate")):
        run = {"task": "offline", "pipeline_status": "completed"}
        if workflow == "linear":
            run["retry_count"] = 0
        else:
            run.update(schema_version=1, run_id=identity, tasks=[], repair_count=0)
        digest = adapter.canonical_digest(run)
        observed = {"argv": ["pytest"], "exit_code": 0, "outcome": "passed"}
        sidecar = {
            "schema_version": 1, "attempt_id": identity,
            "metadata": {"scenario_id": "normal", "category": "normal", "split": "held_out",
                         "variant": variant, "repetition": 1, "execution_mode": "simulated",
                         "model_version": "mock", "prompt_version": "1", "code_version": "1",
                         "environment_version": "offline"},
            "acceptance_contract": contract,
            "observers": [{"producer_id": "observer", "role": "external_observer"}],
            "observations": [{"requirement_id": "check", "producer_id": "observer",
                              "evidence_kind": "check_pass", "attempt_id": identity,
                              "report_sha256": digest, "observed": observed,
                              "source_receipt": {"reference": "offline:receipt",
                                                 "sha256": adapter.canonical_digest(observed)}}],
            "measurements": [{"metric": "end_to_end_seconds", "value": 10, "unit": "seconds",
                              "completeness": "complete", "attempt_id": identity,
                              "report_sha256": digest, "producer_id": "observer",
                              "source_receipt": {"reference": "offline:clock",
                                                 "sha256": adapter.canonical_digest([0, 10])}}],
        }
        manifest["attempts"].append({
            "attempt_id": identity, "scenario_id": "normal", "workflow": workflow,
            "report": reference(tmp_path / f"{identity}-report.json", {"exports": [run]},
                                "/exports/0", report=True),
            "sidecar": reference(tmp_path / f"{identity}-metadata.json", sidecar),
        })
        manifest["expectations"].append({"attempt_id": identity, "acceptance": True})
    path = tmp_path / "manifest.json"
    write_json(path, manifest)
    return path, manifest


def invoke(*arguments):
    completed = subprocess.run(
        [sys.executable, "-m", "tools.devloop_evaluation", *map(str, arguments)],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=False,
    )
    result = json.loads(completed.stdout)
    assert result["exit_code"] == completed.returncode
    assert completed.stderr and "Traceback" not in completed.stderr
    return completed.returncode, result, completed.stderr


def test_actual_entrypoint_evaluate_compare_and_benchmark(tmp_path):
    path, manifest = suite(tmp_path)
    code, result, summary = invoke(
        "evaluate", "--report", tmp_path / "b-report.json", "--pointer", "/exports/0",
        "--metadata", tmp_path / "b-metadata.json", "--workflow", "linear",
    )
    assert code == 0 and result["record"]["acceptance"] is True
    assert result["record"]["source"]["bundle_pointer"] == "/exports/0"
    assert "Acceptance verified" in summary
    for command in ("compare", "benchmark"):
        code, result, summary = invoke(command, "--manifest", path, "--regression")
        assert code == 0 and result["regression"]["status"] == "pass"
        assert result["comparison"]["matched_pairs"] == 1
        assert "1 matched pairs" in summary
    assert result["seed_expectations"]["checked"] == len(manifest["attempts"])
    assert "offline import replay" in result["execution"]


def test_assertion_exit_contract_and_unknown_acceptance_is_valid(tmp_path):
    path, manifest = suite(tmp_path)
    manifest["expectations"][0]["acceptance"] = False
    write_json(path, manifest)
    assert invoke("benchmark", "--manifest", path)[0] == 1
    manifest["regression"][0]["minimum_pairs"] = 3
    write_json(path, manifest)
    assert invoke("compare", "--manifest", path, "--regression")[0] == 3
    # Seed failure takes precedence over inconclusive regression.
    assert invoke("benchmark", "--manifest", path, "--regression")[0] == 1
    sidecar = json.loads((tmp_path / "b-metadata.json").read_text())
    observation = sidecar["observations"][0]
    observation["observed"].update(outcome="failed", exit_code=1)
    observation["source_receipt"]["sha256"] = adapter.canonical_digest(observation["observed"])
    write_json(tmp_path / "b-metadata.json", sidecar)
    code, result, summary = invoke(
        "evaluate", "--report", tmp_path / "b-report.json", "--pointer", "/exports/0",
        "--metadata", tmp_path / "b-metadata.json", "--workflow", "linear",
    )
    assert code == 0 and result["record"]["acceptance"] is False
    assert "Acceptance failed" in summary
    sidecar["observations"] = []
    write_json(tmp_path / "b-metadata.json", sidecar)
    code, result, _ = invoke("evaluate", "--report", tmp_path / "b-report.json",
                             "--pointer", "/exports/0", "--metadata", tmp_path / "b-metadata.json")
    assert code == 0 and result["record"]["acceptance"] is None


@pytest.mark.parametrize("mutation", [
    "raw_digest", "canonical_digest", "escape", "absolute", "pointer", "version",
    "scenario", "sidecar_version", "unknown_field", "missing_digest", "workflow",
])
def test_manifest_rejects_invalid_references_and_versions(tmp_path, mutation):
    path, manifest = suite(tmp_path)
    attempt = manifest["attempts"][0]
    reference = attempt["report"]
    if mutation == "raw_digest":
        reference["raw_file_sha256"] = "0" * 64
    elif mutation == "canonical_digest":
        reference["report_sha256"] = "0" * 64
    elif mutation == "escape":
        reference["path"] = "../b-report.json"
    elif mutation == "absolute":
        reference["path"] = str(tmp_path / "b-report.json")
    elif mutation == "pointer":
        reference["pointer"] = "/exports/01"
    elif mutation == "version":
        manifest["schema_version"] = True
    elif mutation == "scenario":
        manifest["scenarios"][0]["split"] = "development"
    elif mutation == "sidecar_version":
        sidecar_path = tmp_path / "b-metadata.json"
        sidecar = json.loads(sidecar_path.read_text())
        sidecar["schema_version"] = 2
        attempt["sidecar"] = globals()["reference"](sidecar_path, sidecar)
    elif mutation == "unknown_field":
        manifest["execute"] = "anything"
    elif mutation == "missing_digest":
        reference.pop("report_sha256")
    else:
        attempt["workflow"] = None
    write_json(path, manifest)
    code, result, _ = invoke("compare", "--manifest", path)
    assert code == 2 and result["error"]["type"] == "invalid_input"


def test_manifest_rejects_file_and_directory_symlinks(tmp_path):
    path, manifest = suite(tmp_path)
    (tmp_path / "link.json").symlink_to(tmp_path / "b-report.json")
    manifest["attempts"][0]["report"]["path"] = "link.json"
    write_json(path, manifest)
    assert invoke("compare", "--manifest", path)[0] == 2
    (tmp_path / "linked").symlink_to(tmp_path, target_is_directory=True)
    manifest["attempts"][0]["report"]["path"] = "linked/b-report.json"
    write_json(path, manifest)
    assert invoke("compare", "--manifest", path)[0] == 2


@pytest.mark.parametrize("arguments", [[], ["unknown"], ["compare"],
    ["benchmark", "--manifest", "missing", "--live"],
    ["benchmark", "--manifest", "missing", "--approve"],
    ["evaluate", "--report", "missing", "--metadata", "missing"],
])
def test_invalid_arguments_have_structured_output(arguments):
    code, result, stderr = invoke(*arguments)
    assert code == 2 and "invalid_input" == result["error"]["type"]
    assert "missing" not in stderr


def test_help_is_one_json_object():
    assert invoke("--help")[1]["help"]


def test_capacity_failures_are_structured_without_partial_results(tmp_path, monkeypatch, capsys):
    path, _ = suite(tmp_path)
    for name, limit in (("MAX_ATTEMPTS", 1), ("MAX_FILE_BYTES", 10), ("MAX_TOTAL_BYTES", 20)):
        with monkeypatch.context() as patch:
            patch.setattr(adapter, name, limit)
            assert adapter.main(["compare", "--manifest", str(path)]) == 2
            result = json.loads(capsys.readouterr().out)
            assert "comparison" not in result and "error" in result


def test_repeated_manifest_references_consume_shared_read_budget(tmp_path, monkeypatch, capsys):
    path, manifest = suite(tmp_path)
    manifest["attempts"].append(copy.deepcopy(manifest["attempts"][0]))
    write_json(path, manifest)
    expected_bytes = path.stat().st_size + sum(
        (tmp_path / attempt[kind]["path"]).stat().st_size
        for attempt in manifest["attempts"] for kind in ("report", "sidecar")
    )
    monkeypatch.setattr(adapter, "MAX_TOTAL_BYTES", expected_bytes)
    budget = adapter.InputBudget()
    _, records = adapter.load_manifest(path, budget=budget)
    assert len(records) == 2
    assert budget.attempts == 3 and budget.bytes_read == expected_bytes
    before = {file: file.read_bytes() for file in tmp_path.iterdir()}
    monkeypatch.setattr(adapter, "MAX_TOTAL_BYTES", expected_bytes - 1)
    assert adapter.main(["benchmark", "--manifest", str(path)]) == 2
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["exit_code"] == 2 and result["error"]["type"] == "invalid_input"
    assert "comparison" not in result and "seed_expectations" not in result
    assert captured.err and "Traceback" not in captured.err
    assert {file: file.read_bytes() for file in tmp_path.iterdir()} == before


def test_invalid_json_duplicate_keys_and_depth(tmp_path):
    path = tmp_path / "bad.json"
    for raw in (b"{", b'\xff', b'{"schema_version":1,"schema_version":1}',
                b"[" * 66 + b"0" + b"]" * 66):
        path.write_bytes(raw)
        assert invoke("compare", "--manifest", path)[0] == 2


def test_snapshot_selection_does_not_sum_resumed_exports(tmp_path):
    path, manifest = suite(tmp_path)
    earlier = copy.deepcopy(manifest["attempts"][0])
    earlier["snapshot_id"] = "earlier"
    manifest["attempts"][0]["snapshot_id"] = "final"
    manifest["attempts"].append(earlier)
    write_json(path, manifest)
    assert invoke("compare", "--manifest", path)[0] == 2
    manifest["selections"] = {"b": "final"}
    write_json(path, manifest)
    code, result, _ = invoke("benchmark", "--manifest", path)
    assert code == 0 and result["comparison"]["selected_attempts"] == 2


def test_optional_measurement_validation_binding_and_coverage(tmp_path):
    path, manifest = suite(tmp_path)
    sidecar_path = tmp_path / "b-metadata.json"
    sidecar = json.loads(sidecar_path.read_text())
    sidecar["measurements"][0]["value"] = "10"
    manifest["attempts"][0]["sidecar"] = reference(sidecar_path, sidecar)
    write_json(path, manifest)
    code, result, _ = invoke("compare", "--manifest", path)
    assert code == 0
    metric = result["comparison"]["cohorts"]["simulated"]["baseline"]["metrics"]["end_to_end_seconds"]
    assert metric["coverage"]["invalid"] == 1 and metric["p95"] is None
    sidecar["measurements"][0]["attempt_id"] = "other"
    manifest["attempts"][0]["sidecar"] = reference(sidecar_path, sidecar)
    write_json(path, manifest)
    assert invoke("compare", "--manifest", path)[0] == 2


def test_in_process_guards_and_unchanged_input_bytes(tmp_path, monkeypatch, capsys):
    path, _ = suite(tmp_path)
    saved = tmp_path / "saved-report.json"
    saved.write_bytes(b'{"saved":"untouched"}')
    before = {file: file.read_bytes() for file in tmp_path.iterdir() if file.is_file()}

    def forbidden(*args, **kwargs):
        pytest.fail("Offline evaluator reached an execution capability")

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):
        if name in {
            "architech_pipeline.graph", "architech_pipeline.cli", "architech_pipeline.legacy",
            "architech_pipeline.runtime", "architech_pipeline.typesafe_adapter",
            "langgraph", "langchain_openai", "openai", "typesafe", "requests", "httpx",
            "subprocess", "socket",
        }:
            forbidden()
        return original_import(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", forbidden)
        patch.setattr(socket, "socket", forbidden)
        patch.setattr(builtins, "__import__", guarded_import)
        importlib.reload(adapter)
        assert adapter.main(["benchmark", "--manifest", str(path), "--regression"]) == 0
        assert json.loads(capsys.readouterr().out)["comparison"]["matched_pairs"] == 1
    assert {file: file.read_bytes() for file in tmp_path.iterdir() if file.is_file()} == before


@pytest.mark.parametrize("mutation", ["stale_payload", "incorrect_digest"])
def test_observation_receipt_digest_mismatch_is_rejected(tmp_path, mutation):
    path, manifest = suite(tmp_path)
    attempt = manifest["attempts"][0]
    sidecar_path = tmp_path / attempt["sidecar"]["path"]
    sidecar = json.loads(sidecar_path.read_text())
    observation = sidecar["observations"][0]
    if mutation == "stale_payload":
        observation["observed"].update(outcome="failed", exit_code=1)
    else:
        observation["source_receipt"]["sha256"] = "0" * 64
    assert observation["source_receipt"]["sha256"] != adapter.canonical_digest(
        observation["observed"],
    )
    # Refresh the outer file binding so rejection exercises the inner receipt.
    attempt["sidecar"] = reference(sidecar_path, sidecar)
    write_json(path, manifest)
    before = {file: file.read_bytes() for file in tmp_path.iterdir()}
    for command in ("compare", "benchmark"):
        code, result, _ = invoke(command, "--manifest", path)
        assert code == 2 and result["error"]["type"] == "invalid_input"
        assert "comparison" not in result
    code, result, _ = invoke(
        "evaluate", "--report", tmp_path / attempt["report"]["path"],
        "--pointer", "/exports/0", "--metadata", sidecar_path,
        "--workflow", "linear",
    )
    assert code == 2 and result["error"]["type"] == "invalid_input"
    assert "record" not in result
    assert {file: file.read_bytes() for file in tmp_path.iterdir()} == before


def test_imported_commands_and_receipt_paths_are_inert(tmp_path):
    path, manifest = suite(tmp_path)
    marker = tmp_path / "marker"
    command = ["sh", "-c", f"printf executed > {marker}"]
    contract = manifest["contracts"]["checks"]
    contract["requirements"][0]["argv"] = command
    for attempt in manifest["attempts"]:
        report_path = tmp_path / attempt["report"]["path"]
        bundle = json.loads(report_path.read_text())
        bundle["exports"][0]["verification_results"] = [
            {"argv": command, "outcome": "passed", "exit_code": 0},
        ]
        attempt["report"] = reference(report_path, bundle, "/exports/0", report=True)
        sidecar_path = tmp_path / attempt["sidecar"]["path"]
        sidecar = json.loads(sidecar_path.read_text())
        sidecar["acceptance_contract"] = contract
        digest = attempt["report"]["report_sha256"]
        sidecar["observations"][0]["report_sha256"] = digest
        sidecar["observations"][0]["observed"]["argv"] = command
        sidecar["observations"][0]["source_receipt"]["sha256"] = adapter.canonical_digest(
            sidecar["observations"][0]["observed"],
        )
        sidecar["observations"][0]["source_receipt"]["reference"] = str(marker)
        sidecar["measurements"][0]["report_sha256"] = digest
        attempt["sidecar"] = reference(sidecar_path, sidecar)
    write_json(path, manifest)
    before = {file: file.read_bytes() for file in tmp_path.iterdir()}
    for subcommand in ("compare", "benchmark"):
        code, result, _ = invoke(subcommand, "--manifest", path)
        assert code == 0 and result["comparison"]["matched_pairs"] == 1
    for attempt in manifest["attempts"]:
        code, result, _ = invoke(
            "evaluate", "--report", tmp_path / attempt["report"]["path"],
            "--pointer", "/exports/0", "--metadata", tmp_path / attempt["sidecar"]["path"],
            "--workflow", attempt["workflow"],
        )
        assert code == 0 and result["record"]["acceptance"] is True
    assert not marker.exists()
    assert {file: file.read_bytes() for file in tmp_path.iterdir()} == before
