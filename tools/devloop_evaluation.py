"""Bounded, read-only adapters for retained linear and tracked run exports.

This module deliberately imports only the existing offline evaluator. It never
loads a coordinator, follows report paths, executes checks, or initializes models.
The legacy API exports retain their existing observational meanings. Use
load_report for bounded input; load_recorded_run remains an unmodified legacy API.
Acceptance requires explicit bound observations; orchestration completion alone
is not acceptance. Observer identities are supplied declarations, not authenticated
credentials. No receipt reference is opened and no check command is executed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

from architech_pipeline.evaluation import (
    compare_runs,
    evaluate_run,
    load_recorded_run,
)

__all__ = [
    "InputBudget",
    "ValidationError",
    "aggregate_attempts",
    "canonical_digest",
    "compare_attempts",
    "compare_runs",
    "evaluate_acceptance",
    "evaluate_regressions",
    "evaluate_run",
    "load_recorded_run",
    "load_report",
    "match_attempts",
    "nearest_rank",
    "normalize_report",
    "read_json",
    "select_attempts",
    "select_pointer",
    "validate_acceptance_contract",
]

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ATTEMPTS = 1000
MAX_DEPTH = 64
METADATA_FIELDS = (
    "scenario_id", "category", "variant", "repetition", "split",
    "execution_mode", "model_version", "prompt_version", "code_version",
    "environment_version",
)


class ValidationError(ValueError):
    """Invalid or unsupported offline input; messages never echo report content."""


class InputBudget:
    """Share one instance across every input read in an invocation.

    Selected exports count toward the capacity limit, including duplicate exports.
    A failed read consumes its byte allowance and cannot be retried for free.
    """

    def __init__(self):
        self.bytes_read = 0
        self.attempts = 0

    def reserve_attempt(self):
        if self.attempts >= MAX_ATTEMPTS:
            raise ValidationError("Selected-attempt capacity exceeded")
        self.attempts += 1


def _object(value, where):
    if not isinstance(value, dict):
        raise ValidationError(f"{where} must be an object")
    return value


def _array(value, where):
    if not isinstance(value, list):
        raise ValidationError(f"{where} must be an array")
    return value


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{where} must be a nonempty string")
    return value


def _tree(value):
    """Validate depth and the JSON domain without recursive traversal."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise ValidationError("JSON nesting limit exceeded")
        if isinstance(item, dict):
            if any(not isinstance(key, str) for key in item):
                raise ValidationError("JSON object keys must be strings")
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
        elif type(item) is float:
            if not math.isfinite(item):
                raise ValidationError("Nonfinite JSON number")
        elif item is not None and type(item) not in (str, int, bool):
            raise ValidationError("Unsupported JSON value")


def _canonical(value):
    _tree(value)
    try:
        result = json.dumps(
            value, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeError) as exc:
        raise ValidationError("Cannot encode canonical JSON") from exc
    if len(result) > MAX_FILE_BYTES:
        raise ValidationError("Canonical report exceeds file capacity")
    return result


def canonical_digest(value):
    """Identity of canonical UTF-8 JSON, independent of file formatting."""
    return hashlib.sha256(_canonical(value)).hexdigest()


def _pairs(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValidationError("Duplicate JSON object key")
        value[key] = item
    return value


def _constant(_value):
    raise ValidationError("Nonfinite JSON constant")


def read_json(path, *, budget=None):
    """Return (JSON value, raw SHA-256), reading at most the available limit+1.

    The path is an explicit caller input, never a path found inside a report.
    Root arrays are permitted for bundles; selected reports must be objects.
    """
    budget = budget if budget is not None else InputBudget()
    capacity = min(MAX_FILE_BYTES, MAX_TOTAL_BYTES - budget.bytes_read)
    if capacity <= 0:
        raise ValidationError("Cumulative input byte limit exceeded")
    try:
        with Path(path).open("rb") as stream:
            raw = stream.read(capacity + 1)
    except (OSError, ValueError) as exc:
        raise ValidationError("Cannot read JSON input") from exc
    budget.bytes_read += len(raw)
    if len(raw) > capacity:
        raise ValidationError("Input byte limit exceeded")
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_pairs,
            parse_constant=_constant,
        )
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValidationError("Invalid JSON input") from exc
    _tree(value)
    return value, hashlib.sha256(raw).hexdigest()


def select_pointer(value, pointer=""):
    """Select one RFC 6901 object/array location; no expressions or wildcards."""
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        raise ValidationError("Invalid JSON pointer")
    if not pointer:
        return value
    for encoded in pointer[1:].split("/"):
        index = 0
        while index < len(encoded):
            if encoded[index] == "~":
                if index + 1 >= len(encoded) or encoded[index + 1] not in "01":
                    raise ValidationError("Invalid JSON pointer escape")
                index += 1
            index += 1
        token = encoded.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            if token not in value:
                raise ValidationError("JSON pointer does not resolve")
            value = value[token]
        elif isinstance(value, list):
            if (
                not token or not token.isascii() or not token.isdecimal()
                or (len(token) > 1 and token.startswith("0"))
                or len(token) > len(str(len(value)))
            ):
                raise ValidationError("Invalid JSON array index")
            position = int(token)
            if position >= len(value):
                raise ValidationError("JSON pointer does not resolve")
            value = value[position]
        else:
            raise ValidationError("JSON pointer traverses a scalar")
    return value


def _checks(value, where):
    for row in _array(value, where):
        _object(row, "check receipt")
        for field in ("argv", "candidate_id", "outcome", "stdout", "stderr"):
            if field not in row:
                continue
            if field == "argv":
                argv = _array(row[field], "check argv")
                if not argv or any(not isinstance(arg, str) or not arg for arg in argv):
                    raise ValidationError("Invalid check argv")
            elif row[field] is not None and not isinstance(row[field], str):
                raise ValidationError("Invalid check text field")
        if "exit_code" in row and type(row["exit_code"]) is not int:
            raise ValidationError("Invalid check exit code")


def _validate_retained(run):
    # These are precisely the nested structures passed to the legacy evaluator.
    for field in ("baseline_results", "verification_results"):
        _checks(run.get(field, []), field)
    for task in _array(run.get("tasks", []), "tasks"):
        _object(task, "task")
        if "status" in task:
            _text(task["status"], "task status")
        for receipt in _array(task.get("evidence", []), "task evidence"):
            _object(receipt, "task receipt")
            _checks(receipt.get("checks", []), "task checks")


def _adapter(run, workflow):
    if workflow is not None and workflow not in ("linear", "tracked"):
        raise ValidationError("Unknown workflow")
    if any(key in run for key in ("verification_boundaries", "orchestration_cost")):
        raise ValidationError("Derived operator summaries are not source run exports")
    _text(run.get("pipeline_status"), "pipeline_status")
    _text(run.get("task"), "task")
    linear = "retry_count" in run
    tracked = "run_id" in run and "tasks" in run
    if workflow is None:
        if linear == tracked:
            raise ValidationError("Ambiguous or unrecognized workflow; specify workflow")
        workflow = "linear" if linear else "tracked"
    if workflow == "linear":
        if not linear:
            raise ValidationError("Linear source signature is missing")
        if "schema_version" in run:
            raise ValidationError("Only unversioned legacy linear exports are supported")
    else:
        if not tracked:
            raise ValidationError("Tracked source signature is missing")
        _text(run["run_id"], "run_id")
        if type(run.get("schema_version")) is not int or run["schema_version"] != 1:
            raise ValidationError("Unsupported tracked source version")
    _validate_retained(run)
    return workflow


def _metadata(value):
    value = {} if value is None else _object(value, "metadata")
    if value.keys() - set(METADATA_FIELDS):
        raise ValidationError("Unknown benchmark metadata field")
    result = {field: value.get(field) for field in METADATA_FIELDS}
    for field, item in result.items():
        if item is None:
            continue
        if field == "repetition":
            if type(item) is not int or item <= 0:
                raise ValidationError("repetition must be a positive integer")
        else:
            _text(item, "metadata value")
    for field, choices in (
        ("split", ("development", "held_out")),
        ("execution_mode", ("simulated", "live")),
    ):
        if result[field] is not None and result[field] not in choices:
            raise ValidationError("Invalid benchmark metadata enumeration")
    return result


def _number(value, *, count=False):
    if type(value) not in ((int,) if count else (int, float)):
        return False
    try:
        return value >= 0 and math.isfinite(value)
    except (OverflowError, ValueError):
        return False


def _metric(value=None, *, unit, scope, pointer=None, digest=None,
            completeness="unknown", reason="Not measured in source export",
            count=False, mode=None):
    if value is not None and not _number(value, count=count):
        value, completeness, reason = None, "invalid", "Invalid optional numeric telemetry"
    return {
        "value": value, "unit": unit, "scope": scope,
        "provenance": {
            "report_sha256": digest, "pointer": pointer,
            "kind": "simulated" if mode == "simulated" else "source_report",
            "measurement_status": "reported; not independently authenticated",
        },
        "completeness": completeness if value is not None else (
            "invalid" if completeness == "invalid" else "unknown"
        ),
        "reason": reason,
    }


def _metrics(run, workflow, digest, mode, prefix):
    result = {}

    def add(name, value=None, *, unit="count", scope, pointer=None, count=False):
        result[name] = _metric(
            value, unit=unit, scope=scope, digest=digest, mode=mode,
            pointer=prefix + pointer if pointer is not None else None,
            completeness="partial" if value is not None else "unknown",
            reason="Retained export only; full attempt coverage is not established"
            if value is not None else "Not measured in source export",
            count=count,
        )

    for name, unit, scope in (
        ("provider_requests", "count", "provider requests"),
        ("input_tokens", "tokens", "provider input"),
        ("output_tokens", "tokens", "provider output"),
        ("end_to_end_seconds", "seconds", "attempt wall time"),
        ("active_execution_seconds", "seconds", "attempt active execution"),
        ("human_waiting_seconds", "seconds", "attempt human waiting"),
        ("retry_executions", "count", "executed retries"),
        ("confirmed_timeouts", "count", "confirmed tool timeouts"),
        ("confirmed_failures", "count", "confirmed failures"),
        ("human_rescues", "count", "human rescue/intervention"),
        ("plan_approvals", "count", "mandatory plan approvals"),
        ("manual_confirmations", "count", "manual confirmations"),
        ("total_cost", "unknown", "complete attempt cost"),
    ):
        add(name, unit=unit, scope=scope)
    repair_field = "retry_count" if workflow == "linear" else "repair_count"
    add("scheduled_repairs", run.get(repair_field), scope="scheduled repairs",
        pointer="/" + repair_field, count=True)
    add("reserved_worker_calls", run.get("worker_calls") if workflow == "tracked" else None,
        scope="reserved worker calls; not provider requests",
        pointer="/worker_calls" if workflow == "tracked" else None, count=True)
    add("reported_elapsed_seconds", run.get("elapsed_seconds"), unit="seconds",
        scope="unspecified report duration; not established as end-to-end",
        pointer="/elapsed_seconds")
    add("reported_cost_usd", run.get("cost_usd"), unit="USD",
        scope="reported cost; completeness and pricing basis unspecified", pointer="/cost_usd")
    add("reported_human_interruptions", run.get("human_interruptions"),
        scope="unspecified interruptions; not rescue or mandatory approvals",
        pointer="/human_interruptions", count=True)
    jobs = _object(run.get("worker_jobs", {}), "worker_jobs")
    receipts = list(jobs.values())
    archived = []
    for event in _array(run.get("history", []), "history"):
        _object(event, "history event")
        if "explicit_worker_retry" in event and "previous" in event:
            archived.append(_object(event["previous"], "archived worker receipt"))
    receipts.extend(archived)
    durations = []
    for receipt in receipts:
        _object(receipt, "worker receipt")
        for field in ("status", "role", "phase"):
            if field in receipt and receipt[field] is not None:
                _text(receipt[field], "worker receipt field")
        if "result" in receipt:
            _object(receipt["result"], "worker result")
        durations.append(receipt.get("elapsed_seconds"))
    add("retained_worker_receipts", len(receipts) if "worker_jobs" in run or archived else None,
        scope="retained and explicitly archived worker receipts", count=True)
    add("archived_retry_receipts", len(archived) if "history" in run else None,
        scope="archived previous receipts; not proof a retry executed", count=True)
    valid_durations = [value for value in durations if _number(value)]
    try:
        effort = sum(valid_durations) if valid_durations else None
    except OverflowError as exc:
        raise ValidationError("Nonfinite worker effort arithmetic") from exc
    add("worker_effort_seconds", effort, unit="seconds",
        scope="sum of retained worker durations; never wall-clock makespan")
    result["worker_effort_seconds"]["coverage"] = {
        "retained_receipts": len(receipts), "measured": len(valid_durations),
        "unknown": sum(value is None for value in durations),
        "invalid": sum(value is not None and not _number(value) for value in durations),
    }
    if effort is not None and not _number(effort):
        raise ValidationError("Nonfinite worker effort arithmetic")
    telemetry = _object(run.get("telemetry", {}), "telemetry")
    nodes = _object(telemetry.get("node_seconds", {}), "node_seconds")
    node_values = list(nodes.values())
    node_sum = None
    if node_values and all(_number(value) for value in node_values):
        try:
            node_sum = sum(node_values)
        except OverflowError as exc:
            raise ValidationError("Nonfinite node timing arithmetic") from exc
        if not _number(node_sum):
            raise ValidationError("Nonfinite node timing arithmetic")
    add("automated_node_seconds", node_sum, unit="seconds",
        scope="summed automated node effort excluding human response waits",
        pointer="/telemetry/node_seconds")
    if any(value is not None and not _number(value) for value in node_values):
        result["automated_node_seconds"].update(
            completeness="invalid", reason="Invalid optional node duration",
        )
    add("check_wall_seconds", telemetry.get("check_wall_seconds"), unit="seconds",
        scope="reported check batches only; not end-to-end attempt time",
        pointer="/telemetry/check_wall_seconds")
    return result


MAX_REQUIREMENTS = 100
MAX_OBSERVATIONS = 1000
ACCEPTANCE_LIMITATIONS = (
    "Offline validation cannot authenticate supplied observers or report honesty.",
    "Observer roles are caller declarations; agent assertions cannot satisfy requirements.",
    (
        "Acceptance covers only declared predicates and supplied verification scopes; "
        "scope declarations are not measured code coverage."
    ),
    "Receipt references, artifact IDs and argv are inert data; no paths or commands are followed.",
)


def _sha256(value):
    if (
        not isinstance(value, str) or len(value) != 64
        or any(char not in "0123456789abcdef" for char in value)
    ):
        raise ValidationError("Invalid SHA-256 digest")
    return value


def _argv(value):
    if not isinstance(value, list) or not value or any(
        not isinstance(arg, str) or not arg or "\x00" in arg for arg in value
    ):
        raise ValidationError("Invalid acceptance argv")
    return value


def _pointer_syntax(pointer):
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")):
        raise ValidationError("Invalid acceptance JSON pointer")
    if pointer:
        for token in pointer[1:].split("/"):
            decoded = token.replace("~1", "/").replace("~0", "~")
            select_pointer({decoded: None}, "/" + token)


def validate_acceptance_contract(contract):
    """Validate v1 requirements and compute their canonical identity.

    Shape: {schema_version:1, contract_id, requirements, requirements_sha256?}.
    Requirements have id, predicate and predicate-specific fields. Unknown
    predicates remain unsupported rather than establishing acceptance. Empty
    contracts are valid input but cannot establish acceptance.
    """
    if contract is None:
        return None
    _canonical(contract)
    _object(contract, "acceptance contract")
    if contract.keys() - {
        "schema_version", "contract_id", "requirements", "requirements_sha256",
    }:
        raise ValidationError("Unknown acceptance contract field")
    if type(contract.get("schema_version")) is not int or contract["schema_version"] != 1:
        raise ValidationError("Unsupported acceptance contract version")
    _text(contract.get("contract_id"), "contract_id")
    requirements = _array(contract.get("requirements"), "requirements")
    if len(requirements) > MAX_REQUIREMENTS:
        raise ValidationError("Requirement capacity exceeded")
    seen = set()
    for requirement in requirements:
        _object(requirement, "requirement")
        identity = _text(requirement.get("id"), "requirement id")
        if identity in seen:
            raise ValidationError("Duplicate requirement id")
        seen.add(identity)
        predicate = _text(requirement.get("predicate"), "predicate")
        fields = {
            "check_pass": {"argv"},
            "artifact_sha256": {"artifact_id", "sha256"},
            "state_equals": {"pointer", "expected"},
        }.get(predicate)
        if fields is None:
            continue
        if set(requirement) != {"id", "predicate"} | fields:
            raise ValidationError("Invalid predicate fields")
        if predicate == "check_pass":
            _argv(requirement["argv"])
        elif predicate == "artifact_sha256":
            _text(requirement["artifact_id"], "logical artifact id")
            _sha256(requirement["sha256"])
        else:
            _pointer_syntax(requirement["pointer"])
    digest = canonical_digest(requirements)
    if (
        "requirements_sha256" in contract
        and _sha256(contract["requirements_sha256"]) != digest
    ):
        raise ValidationError("Acceptance requirements digest mismatch")
    return {**contract, "requirements_sha256": digest}


def _observer_roles(observers):
    roles = {}
    for observer in _array(observers, "observers"):
        _object(observer, "observer")
        if set(observer) != {"producer_id", "role"}:
            raise ValidationError("Invalid observer fields")
        identity = _text(observer["producer_id"], "producer_id")
        role = observer["role"]
        if role not in ("coordinator", "external_observer", "agent"):
            raise ValidationError("Unsupported observer role")
        if identity in roles:
            raise ValidationError("Duplicate observer identity")
        roles[identity] = role
    return roles


def _verification_scope(value):
    if value is None:
        return {
            "kind": "unclassified", "scope": ["Predicate observation only"],
            "limitations": ["No broader behavior or coverage inferred"],
        }
    _object(value, "verification scope")
    if set(value) != {"kind", "scope", "limitations"}:
        raise ValidationError("Invalid verification scope fields")
    if value["kind"] not in ("tested", "compiled", "simulated", "analyzed"):
        raise ValidationError("Invalid verification scope kind")
    for field in ("scope", "limitations"):
        for entry in _array(value[field], "verification scope text"):
            _text(entry, "verification scope text")
    if not value["scope"]:
        raise ValidationError("Verification scope must be nonempty")
    return value


def _observations(value, requirements, roles):
    rows = _array(value, "observations")
    if len(rows) > MAX_OBSERVATIONS:
        raise ValidationError("Observation capacity exceeded")
    result, seen, payloads = [], set(), {}
    required = {
        "requirement_id", "producer_id", "evidence_kind", "attempt_id",
        "report_sha256", "source_receipt", "observed",
    }
    for row in rows:
        _object(row, "observation")
        if not required <= row.keys() or row.keys() - required - {
            "candidate_id", "verification_scope",
        }:
            raise ValidationError("Invalid observation fields")
        if _text(row["requirement_id"], "requirement_id") not in requirements:
            raise ValidationError("Observation references unknown requirement")
        if _text(row["producer_id"], "producer_id") not in roles:
            raise ValidationError("Observation references undeclared observer")
        _text(row["attempt_id"], "observation attempt_id")
        _sha256(row["report_sha256"])
        if row.get("candidate_id") is not None:
            _text(row["candidate_id"], "observation candidate_id")
        receipt = _object(row["source_receipt"], "source receipt")
        if set(receipt) != {"reference", "sha256"}:
            raise ValidationError("Invalid source receipt fields")
        _text(receipt["reference"], "receipt reference")
        if _sha256(receipt["sha256"]) != canonical_digest(row["observed"]):
            raise ValidationError("Observation receipt digest mismatch")
        observed = _object(row["observed"], "observed payload")
        kind = row["evidence_kind"]
        if kind == "check_pass":
            _argv(observed.get("argv"))
            if type(observed.get("exit_code")) is not int:
                raise ValidationError("Invalid observed check exit code")
            _text(observed.get("outcome"), "observed check outcome")
            if observed["outcome"] == "passed" and observed["exit_code"] != 0:
                raise ValidationError("Passed check has nonzero exit code")
        elif kind == "artifact_sha256":
            if observed.keys() - {"artifact_id", "sha256", "exists"}:
                raise ValidationError("Invalid observed artifact fields")
            _text(observed.get("artifact_id"), "observed artifact id")
            if "sha256" not in observed:
                raise ValidationError("Missing observed artifact digest field")
            if observed["sha256"] is not None:
                _sha256(observed["sha256"])
            if "exists" in observed and type(observed["exists"]) is not bool:
                raise ValidationError("Invalid artifact existence flag")
            if observed.get("exists") is False and observed["sha256"] is not None:
                raise ValidationError("Absent artifact has a digest")
        elif kind == "state_equals":
            if set(observed) != {"state"}:
                raise ValidationError("Invalid observed state fields")
        else:
            raise ValidationError("Unsupported observation evidence kind")
        _verification_scope(row.get("verification_scope"))
        # Contradictory payloads for the same requirement and binding reject input,
        # even when two declared producers supplied them. Different stale bindings
        # remain separate observations and can establish neither current verdict.
        binding = (
            row["requirement_id"], row["attempt_id"], row["report_sha256"],
            row.get("candidate_id"),
        )
        payload = canonical_digest({"kind": kind, "observed": observed})
        if binding in payloads and payloads[binding] != payload:
            raise ValidationError("Conflicting duplicate observations")
        payloads[binding] = payload
        identity = canonical_digest(row)
        if identity not in seen:
            result.append(row)
            seen.add(identity)
    return result


def _coordinator_checks(run):
    """Only retained check receipt locations, never arbitrary report pointers."""
    checks = {
        f"/verification_results/{index}": receipt
        for index, receipt in enumerate(run.get("verification_results", []))
    }
    for task_index, task in enumerate(run.get("tasks", [])):
        for evidence_index, evidence in enumerate(task.get("evidence", [])):
            for check_index, receipt in enumerate(evidence.get("checks", [])):
                pointer = (
                    f"/tasks/{task_index}/evidence/{evidence_index}"
                    f"/checks/{check_index}"
                )
                checks[pointer] = receipt
    return checks


def _predicate_verdict(requirement, observed):
    predicate = requirement["predicate"]
    if predicate == "check_pass":
        if observed["argv"] != requirement["argv"]:
            return None
        if observed["outcome"] == "passed" and observed["exit_code"] == 0:
            return True
        if observed["exit_code"] != 0 or observed["outcome"] in (
            "failed", "accepted_baseline", "timeout", "timed_out", "error",
        ):
            return False
    elif predicate == "artifact_sha256":
        if observed["artifact_id"] != requirement["artifact_id"]:
            return None
        if observed.get("exists") is False:
            return False
        if observed["sha256"] is not None:
            return observed["sha256"] == requirement["sha256"]
    elif predicate == "state_equals":
        try:
            actual = select_pointer(observed["state"], requirement["pointer"])
        except ValidationError:
            return None
        # Canonical JSON comparison is type-sensitive, including bool versus int.
        return _canonical(actual) == _canonical(requirement["expected"])
    return None


def evaluate_acceptance(run, *, attempt_id=None, contract=None,
                        observations=None, observers=None):
    """Evaluate supplied receipts without executing commands or reading references.

    Observers are [{producer_id, role}], with roles coordinator, external_observer
    or agent. Every observation binds requirement_id, producer_id, evidence_kind,
    attempt_id and report_sha256, with optional candidate_id/verification_scope.
    source_receipt is {reference, sha256}; its digest covers the observed payload.
    External references are opaque labels. Coordinator references must identify an
    identical retained check receipt, with a nonmissing current candidate binding.
    Historical exports without candidate identities need external observations.
    Artifact payloads use {artifact_id, sha256, exists?}; null digest is unknown,
    explicit exists:false is a violation. State payloads use {state: JSON}.
    """
    _object(run, "source report")
    _validate_retained(run)
    digest = canonical_digest(run)
    if attempt_id is not None:
        _text(attempt_id, "attempt_id")
    observations = [] if observations is None else observations
    observers = [] if observers is None else observers
    _canonical({"contract": contract, "observations": observations, "observers": observers})
    contract = validate_acceptance_contract(contract)
    roles = _observer_roles(observers)
    requirements = {row["id"]: row for row in contract["requirements"]} if contract else {}
    observations = _observations(observations, requirements, roles)
    candidate = _object(run.get("candidate", {}), "candidate").get("id")
    if candidate is not None:
        _text(candidate, "candidate id")
    checks = _coordinator_checks(run)
    rows = []
    supported = {"check_pass", "artifact_sha256", "state_equals"}
    for identity, requirement in requirements.items():
        verdicts, reasons, scopes = [], [], []
        if requirement["predicate"] not in supported:
            reasons.append("Unsupported predicate")
        for observation in observations:
            if observation["requirement_id"] != identity:
                continue
            role = roles[observation["producer_id"]]
            if role == "agent":
                reasons.append("Agent assertion is not acceptance evidence")
                continue
            if (
                attempt_id is None or observation["attempt_id"] != attempt_id
                or observation["report_sha256"] != digest
            ):
                reasons.append("Missing or stale attempt/report binding")
                continue
            observed_candidate = observation.get("candidate_id")
            if observed_candidate is not None and observed_candidate != candidate:
                reasons.append("Stale candidate binding")
                continue
            if observation["evidence_kind"] != requirement["predicate"]:
                reasons.append("Evidence kind does not support predicate")
                continue
            if role == "coordinator":
                retained = checks.get(observation["source_receipt"]["reference"])
                if (
                    observation["evidence_kind"] != "check_pass"
                    or not candidate or observed_candidate != candidate
                    or retained is None or retained.get("candidate_id") != candidate
                    or canonical_digest(retained) != canonical_digest(observation["observed"])
                ):
                    reasons.append("Coordinator receipt lacks current retained candidate binding")
                    continue
            verdict = _predicate_verdict(requirement, observation["observed"])
            if verdict is None:
                reasons.append("Observation does not establish predicate result")
                continue
            verdicts.append(verdict)
            scopes.append(_verification_scope(observation.get("verification_scope")))
        if True in verdicts and False in verdicts:
            raise ValidationError("Contradictory current acceptance evidence")
        verdict = False if False in verdicts else True if True in verdicts else None
        if not verdicts:
            reasons.append("No sufficient current observation")
        rows.append({
            "id": identity, "verdict": verdict, "evidence_count": len(verdicts),
            "reasons": list(dict.fromkeys(reasons)), "verification_scopes": scopes,
        })
    completed = run.get("pipeline_status") == "completed"
    # Explicit unfinished tracked tasks cannot be hidden by an outer completion label.
    completed = completed and all(task.get("status") == "completed" for task in run.get("tasks", []))
    reasons = []
    if not rows:
        reasons.append("Missing or empty acceptance contract")
    if not completed:
        reasons.append("Workflow or tracked tasks are not completed")
    if any(row["verdict"] is False for row in rows):
        verdict = False
    elif rows and completed and all(row["verdict"] is True for row in rows):
        verdict = True
    else:
        verdict = None
    return {
        "verdict": verdict, "contract": contract, "observations": observations,
        "requirements": rows, "reasons": reasons,
        "current_candidate_id": candidate, "workflow_completed": completed,
        "limitations": list(ACCEPTANCE_LIMITATIONS),
    }


def normalize_report(run, *, workflow=None, metadata=None, attempt_id=None,
                     snapshot_id=None, raw_file_sha256=None, pointer="",
                     acceptance_contract=None, observations=None, observers=None):
    """Normalize a source export and assess separately supplied acceptance evidence.

    Explicit attempt IDs are required by future aggregation, not invented from a
    run ID or report digest. Distinct exports of a resumed run remain snapshots.
    Missing benchmark identities remain null and cannot establish matched cases.
    """
    _object(run, "source report")
    digest = canonical_digest(run)
    workflow = _adapter(run, workflow)
    metadata = _metadata(metadata)
    if attempt_id is not None:
        _text(attempt_id, "attempt_id")
    if snapshot_id is not None:
        _text(snapshot_id, "snapshot_id")
    if raw_file_sha256 is not None and (
        not isinstance(raw_file_sha256, str) or len(raw_file_sha256) != 64
        or any(char not in "0123456789abcdef" for char in raw_file_sha256)
    ):
        raise ValidationError("Invalid raw file digest")
    # Validate pointer syntax even for callers normalizing an already selected object.
    if pointer:
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            raise ValidationError("Invalid source bundle pointer")
        select_pointer({pointer: None}, "")  # No report-derived lookup or effects.
        for token in pointer[1:].split("/"):
            select_pointer({token.replace("~1", "/").replace("~0", "~"): None}, "/" + token)
    metrics = _metrics(run, workflow, digest, metadata["execution_mode"], pointer)
    # Preserve the old evaluator's meanings, sanitizing only invalid optional numbers
    # that could otherwise overflow its historical math.isfinite implementation.
    legacy_input = dict(run)
    for field in ("elapsed_seconds", "cost_usd"):
        if field in legacy_input and not _number(legacy_input[field]):
            legacy_input[field] = None
    legacy_summary = evaluate_run(legacy_input)
    assessment = evaluate_acceptance(
        run, attempt_id=attempt_id, contract=acceptance_contract,
        observations=observations, observers=observers,
    )
    diagnostics = list(assessment["reasons"])
    if attempt_id is None:
        diagnostics.append("Missing attempt_id; record is ungrouped")
    missing = [field for field, value in metadata.items() if value is None]
    if missing:
        diagnostics.append("Incomplete benchmark metadata prevents controlled matching")
    for name, metric in metrics.items():
        if metric["completeness"] == "invalid":
            diagnostics.append("Invalid optional metric: " + name)
    return {
        "schema_version": 1,
        "source": {
            "workflow": workflow, "report_sha256": digest,
            "raw_file_sha256": raw_file_sha256,
            "source_schema_version": run.get("schema_version"),
            "bundle_pointer": pointer or None,
        },
        "attempt_id": attempt_id, "snapshot_id": snapshot_id or digest,
        "metadata": metadata, "workflow_status": run["pipeline_status"],
        "declared_completed": run["pipeline_status"] == "completed",
        "acceptance_contract": assessment["contract"],
        "observations": assessment["observations"],
        "observers": [] if observers is None else observers,
        "acceptance": assessment["verdict"],
        "acceptance_details": {
            key: value for key, value in assessment.items()
            if key not in ("contract", "observations", "verdict")
        },
        "metrics": metrics, "legacy_summary": legacy_summary,
        "diagnostics": diagnostics,
    }


def load_report(path, *, pointer="", budget=None, **options):
    """Bounded file/bundle adapter. Share budget across all invocation inputs."""
    if "raw_file_sha256" in options:
        raise ValidationError("Raw digest is computed from input bytes")
    budget = budget if budget is not None else InputBudget()
    budget.reserve_attempt()
    bundle, raw_digest = read_json(path, budget=budget)
    report = select_pointer(bundle, pointer)
    return normalize_report(
        report, pointer=pointer, raw_file_sha256=raw_digest, **options,
    )


VERSION_DIMENSIONS = (
    "model_version", "prompt_version", "code_version", "environment_version",
)
TERMINAL_STATUSES = {"completed", "failed", "cancelled", "aborted"}


def _finite(value):
    try:
        valid = math.isfinite(value)
    except (OverflowError, ValueError) as exc:
        raise ValidationError("Nonfinite aggregate arithmetic") from exc
    if not valid:
        raise ValidationError("Nonfinite aggregate arithmetic")
    return value


def _sum(values):
    try:
        return _finite(sum(values))
    except OverflowError as exc:
        raise ValidationError("Nonfinite aggregate arithmetic") from exc


def nearest_rank(values, percentile):
    """Nearest-rank quantile; an empty sample has no quantile."""
    if not _number(percentile) or not 0 < percentile <= 1:
        raise ValidationError("Percentile must be in (0, 1]")
    values = list(values)
    if any(not _number(value) for value in values):
        raise ValidationError("Invalid percentile sample")
    return sorted(values)[math.ceil(percentile * len(values)) - 1] if values else None


def _normalized_record(record):
    # This boundary accepts adapter records, not raw run exports. File importers
    # must normalize reports and evaluate evidence before calling this layer.
    _object(record, "normalized record")
    _canonical(record)
    if type(record.get("schema_version")) is not int or record["schema_version"] != 1:
        raise ValidationError("Unsupported normalized record version")
    _text(record.get("attempt_id"), "attempt_id required for aggregation")
    _text(record.get("snapshot_id"), "snapshot_id")
    source = _object(record.get("source"), "normalized source")
    if source.get("workflow") not in ("linear", "tracked"):
        raise ValidationError("Invalid normalized workflow")
    _sha256(source.get("report_sha256"))
    _text(record.get("workflow_status"), "workflow_status")
    if record.get("acceptance") is not None and type(record["acceptance"]) is not bool:
        raise ValidationError("Invalid acceptance verdict")
    contract = validate_acceptance_contract(record.get("acceptance_contract"))
    details = _object(record.get("acceptance_details"), "acceptance details")
    for row in _array(details.get("requirements"), "requirement verdicts"):
        _object(row, "requirement verdict")
        if row.get("verdict") is not None and type(row["verdict"]) is not bool:
            raise ValidationError("Invalid requirement verdict")
    if record.get("acceptance") is True and (
        record["workflow_status"] != "completed" or not contract
        or not contract["requirements"] or details.get("workflow_completed") is not True
    ):
        raise ValidationError("Successful record lacks completed acceptance contract")
    _object(record.get("metrics"), "normalized metrics")
    return {**record, "metadata": _metadata(record.get("metadata"))}


def _snapshot_signature(record):
    # Formatting and bundle placement do not create new executions. Evidence,
    # metadata, values and snapshot labels still must agree exactly.
    source = {key: value for key, value in record["source"].items()
              if key not in ("raw_file_sha256", "bundle_pointer")}
    metrics = {}
    for name, metric in record["metrics"].items():
        _object(metric, "normalized metric")
        provenance = _object(metric.get("provenance"), "metric provenance")
        metrics[name] = {**metric, "provenance": {
            key: value for key, value in provenance.items() if key != "pointer"
        }}
    return canonical_digest({**record, "source": source, "metrics": metrics})


def select_attempts(records, *, selections=None):
    """Deduplicate exports and select one snapshot per explicitly named attempt.

    selections maps attempt_id to a snapshot_id string, or to an object with
    snapshot_id and/or report_sha256. Distinct resumed snapshots require an
    explicit selection; cumulative counters are never added across snapshots.
    Conflicting metadata/evidence for the same snapshot rejects the input.
    """
    records = _array(records, "normalized records")
    if len(records) > MAX_ATTEMPTS:
        raise ValidationError("Selected-attempt capacity exceeded")
    selections = {} if selections is None else _object(selections, "snapshot selections")
    grouped = {}
    for record in records:
        record = _normalized_record(record)
        snapshots = grouped.setdefault(record["attempt_id"], {})
        key = record["snapshot_id"]
        signature = _snapshot_signature(record)
        if key in snapshots and snapshots[key][0] != signature:
            raise ValidationError("Conflicting exports for the same snapshot")
        snapshots.setdefault(key, (signature, record))
    if selections.keys() - grouped.keys():
        raise ValidationError("Snapshot selection references unknown attempt")
    result = []
    for identity in sorted(grouped):
        candidates = [entry[1] for entry in grouped[identity].values()]
        if identity in selections:
            selector = selections[identity]
            if isinstance(selector, str):
                selector = {"snapshot_id": _text(selector, "selected snapshot")}
            _object(selector, "snapshot selector")
            if not selector or selector.keys() - {"snapshot_id", "report_sha256"}:
                raise ValidationError("Invalid snapshot selector")
            for key, value in selector.items():
                _sha256(value) if key == "report_sha256" else _text(value, key)
            candidates = [row for row in candidates if all(
                (row["source"][key] if key == "report_sha256" else row[key]) == value
                for key, value in selector.items()
            )]
        if len(candidates) != 1:
            raise ValidationError("Ambiguous or unresolved attempt snapshot selection")
        result.append(candidates[0])
    return result


def _metric_summary(records, name):
    coverage = {"eligible": len(records), "measured": 0,
                "complete": 0, "partial": 0, "unknown": 0, "invalid": 0}
    complete, measured, signatures = [], [], set()
    subtotals = {}
    for record in records:
        metric = _object(record["metrics"].get(name, {}), "metric")
        status = metric.get("completeness", "unknown")
        if status not in ("complete", "partial", "unknown", "invalid"):
            raise ValidationError("Invalid metric completeness")
        value = metric.get("value")
        if status in ("complete", "partial"):
            if not _number(value, count=metric.get("unit") in ("count", "tokens")):
                status = "invalid"
            else:
                unit = _text(metric.get("unit"), "metric unit")
                scope = _text(metric.get("scope"), "metric scope")
                signatures.add((unit, scope))
                subtotals.setdefault(unit, []).append(value)
                measured.append(value)
                if status == "complete":
                    complete.append(value)
        coverage[status] += 1
    coverage["measured"] = len(measured)
    coverage["complete_fraction"] = len(complete) / len(records) if records else None
    comparable = len(signatures) == 1
    full = bool(records) and comparable and len(complete) == len(records)
    unit, scope = next(iter(signatures)) if comparable else (None, None)
    # Partial observations contribute only to explicitly labeled subtotals.
    # Percentiles and means use complete observations of one unit/scope.
    samples = complete if comparable else []
    total = _sum(complete) if full else None
    return {
        "unit": unit, "scope": scope, "coverage": coverage,
        "full_coverage": full, "total": total,
        "measured_subtotals_by_unit": {key: _sum(values)
                                       for key, values in sorted(subtotals.items())},
        "sample_count": len(samples),
        "mean": _finite(_sum(samples) / len(samples)) if samples else None,
        "p50": nearest_rank(samples, 0.50), "p95": nearest_rank(samples, 0.95),
        "reason": None if full else "Incomplete coverage or inconsistent units/scopes",
    }


def aggregate_attempts(records, *, selections=None):
    """Aggregate selected normalized attempts in exactly one execution cohort.

    Unknown/pending acceptance remains in the success-rate denominator. Cost per
    success includes every failed/unknown attempt's cost and requires complete,
    same-currency costs. These are supplied measurements, never inferred prices.
    """
    records = select_attempts(records, selections=selections)
    modes = {row["metadata"]["execution_mode"] for row in records}
    if len(modes) > 1:
        raise ValidationError("Execution cohorts must be aggregated separately")
    count = len(records)
    successes = sum(row["acceptance"] is True for row in records)
    failures = sum(row["acceptance"] is False for row in records)
    known = successes + failures
    requirements = [item for row in records for item in row["acceptance_details"]["requirements"]]
    metrics = {name: _metric_summary(records, name) for name in sorted(
        {"total_cost", "end_to_end_seconds"} | {
            name for row in records for name in row["metrics"]
        }
    )}
    cost = metrics["total_cost"]
    return {
        "attempts": count, "verified_successes": successes,
        "verified_failures": failures, "unknown_acceptance": count - known,
        "pending_workflows": sum(row["workflow_status"] not in TERMINAL_STATUSES
                                 for row in records),
        "success_rate": successes / count if count else None,
        "success_rate_denominator": count,
        "acceptance_coverage": {
            "known_attempts": known, "eligible_attempts": count,
            "fraction": known / count if count else None,
            "known_requirements": sum(item["verdict"] is not None for item in requirements),
            "declared_requirements": len(requirements),
        },
        "execution_mode": next(iter(modes)) if modes else None,
        "cost_basis": "synthetic" if modes == {"simulated"} else "supplied; not authenticated",
        "total_cost": cost["total"], "cost_unit": cost["unit"],
        "measured_cost_subtotals_by_unit": cost["measured_subtotals_by_unit"],
        "cost_per_success": _finite(cost["total"] / successes)
        if cost["full_coverage"] and successes else None,
        "metrics": metrics,
    }


def _comparison_spec(spec):
    _object(spec, "comparison")
    if spec.keys() - {"baseline", "candidate", "treatment_dimensions"}:
        raise ValidationError("Unknown comparison field")
    arms = {}
    for name in ("baseline", "candidate"):
        arm = _object(spec.get(name), "comparison arm")
        if set(arm) != {"workflow", "variant"} or arm["workflow"] not in ("linear", "tracked"):
            raise ValidationError("Invalid comparison arm")
        _text(arm["variant"], "arm variant")
        arms[name] = arm
    if arms["baseline"] == arms["candidate"]:
        raise ValidationError("Comparison arms must differ")
    treatments = _array(spec.get("treatment_dimensions", []), "treatment dimensions")
    if any(field not in VERSION_DIMENSIONS for field in treatments):
        raise ValidationError("Invalid treatment dimension")
    if len(set(treatments)) != len(treatments):
        raise ValidationError("Duplicate treatment dimension")
    return arms, treatments


def match_attempts(records, comparison, *, selections=None):
    """Match eligible observational cases; matching labels do not prove control.

    Every metadata identity is required, including declared treatment versions.
    Only declared version treatments may differ. Split, mode, requirements,
    repetition, scenario and category always match. Duplicate arm keys reject.
    """
    records = select_attempts(records, selections=selections)
    arms, treatments = _comparison_spec(comparison)
    groups, unmatched = {}, []
    for record in records:
        metadata = record["metadata"]
        arm_names = [name for name, arm in arms.items()
                     if arm["workflow"] == record["source"]["workflow"]
                     and arm["variant"] == metadata["variant"]]
        reasons = []
        if not arm_names:
            reasons.append("Record does not belong to either comparison arm")
        missing = [name for name in METADATA_FIELDS if metadata[name] is None]
        if missing:
            reasons.append("Missing metadata: " + ", ".join(missing))
        contract = record.get("acceptance_contract")
        if not contract or not contract["requirements"]:
            reasons.append("Missing nonempty acceptance contract")
        if reasons:
            unmatched.append({"attempt_id": record["attempt_id"], "reasons": reasons})
            continue
        key = json.dumps([
            [name, metadata[name]] for name in METADATA_FIELDS
            if name != "variant" and name not in treatments
        ] + [["requirements_sha256", contract["requirements_sha256"]]], sort_keys=True)
        group = groups.setdefault(key, {})
        arm = arm_names[0]
        if arm in group:
            raise ValidationError("Ambiguous comparison pair: duplicate arm identity")
        group[arm] = record
    pairs = []
    for key in sorted(groups):
        group = groups[key]
        if len(group) != 2:
            record = next(iter(group.values()))
            unmatched.append({"attempt_id": record["attempt_id"], "reasons": [
                (
                    "No counterpart with matching scenario/category/repetition, contract, "
                    "split, execution mode and non-treatment versions"
                ),
            ]})
            continue
        metadata = group["baseline"]["metadata"]
        pairs.append({**group, "category": metadata["category"],
                      "split": metadata["split"], "execution_mode": metadata["execution_mode"]})
    return {
        "records": records, "pairs": pairs,
        "unmatched": sorted(unmatched, key=lambda row: row["attempt_id"]),
        "matched_pairs": len(pairs), "selected_attempts": len(records),
        "treatment_dimensions": treatments,
        "limitations": ["Matched supplied labels establish observational eligibility only.",
                        "Simulated repetitions are not independent live model measurements."],
    }


def compare_attempts(records, comparison, *, selections=None):
    """Return all-attempt and matched-only summaries, separated by mode/category."""
    result = match_attempts(records, comparison, selections=selections)
    arms, _ = _comparison_spec(comparison)
    cohorts = {}
    for mode in ("simulated", "live"):
        members = [row for row in result["records"] if row["metadata"]["execution_mode"] == mode]
        if not members:
            continue
        pairs = [pair for pair in result["pairs"] if pair["execution_mode"] == mode]
        categories = sorted({row["metadata"]["category"] for row in members
                             if row["metadata"]["category"] is not None})
        summaries = {"matched_pairs": len(pairs), "all_attempts": {}, "per_category": {}}
        for arm, identity in arms.items():
            summaries[arm] = aggregate_attempts([pair[arm] for pair in pairs])
            summaries["all_attempts"][arm] = aggregate_attempts([
                row for row in members if row["source"]["workflow"] == identity["workflow"]
                and row["metadata"]["variant"] == identity["variant"]
            ])
        for category in categories:
            subset = [pair for pair in pairs if pair["category"] == category]
            summaries["per_category"][category] = {
                "matched_pairs": len(subset),
                **{arm: aggregate_attempts([pair[arm] for pair in subset]) for arm in arms},
                "selected_attempts": sum(row["metadata"]["category"] == category for row in members),
            }
        cohorts[mode] = summaries
    return {**result, "cohorts": cohorts}


def _regression_rule(rule):
    _object(rule, "regression rule")
    required = {"metric", "statistic", "scope", "direction", "mode",
                "maximum_regression", "minimum_pairs"}
    if not required <= rule.keys() or rule.keys() - required - {"category"}:
        raise ValidationError("Invalid regression rule fields")
    _text(rule["metric"], "regression metric")
    if rule["scope"] not in ("overall", "category"):
        raise ValidationError("Invalid regression scope")
    if rule["scope"] == "category":
        _text(rule.get("category"), "regression category")
    elif "category" in rule:
        raise ValidationError("Overall rule cannot specify category")
    if rule["direction"] not in ("higher_better", "lower_better"):
        raise ValidationError("Invalid regression direction")
    if rule["mode"] not in ("absolute", "relative"):
        raise ValidationError("Invalid regression mode")
    if not _number(rule["maximum_regression"]):
        raise ValidationError("Invalid regression bound")
    if type(rule["minimum_pairs"]) is not int or rule["minimum_pairs"] <= 0:
        raise ValidationError("minimum_pairs must be positive")
    special = rule["metric"] in ("success_rate", "cost_per_success")
    if rule["statistic"] not in (("rate",) if special else ("total", "mean", "p50", "p95")):
        raise ValidationError("Invalid regression statistic")


def _regression_value(summary, rule):
    name = rule["metric"]
    if name == "success_rate":
        if summary["unknown_acceptance"]:
            return None, None
        return summary["success_rate"], ("fraction", "accepted attempts / all attempts")
    if name == "cost_per_success":
        cost = summary["metrics"]["total_cost"]
        if summary["unknown_acceptance"] or not cost["full_coverage"]:
            return None, None
        return summary["cost_per_success"], (cost["unit"], cost["scope"])
    metric = summary["metrics"].get(name)
    if not metric or not metric["full_coverage"]:
        return None, None
    return metric[rule["statistic"]], (metric["unit"], metric["scope"])


def evaluate_regressions(comparison, rules):
    """Apply held-out-only rules to a match_attempts/compare_attempts result.

    Relative bounds are fractions (0.1 means 10%). Equality with the bound
    passes, including floating-point differences within a relative tolerance of
    1e-12 (math.isclose, with zero absolute tolerance). Larger excesses fail;
    a zero bound permits no positive regression. Reported deltas stay unrounded.
    Missing coverage, unknown success, zero relative baselines and
    insufficient pairs are inconclusive. Each execution mode gets its own rule
    results; development pairs never satisfy a held-out sample minimum.
    """
    rules = _array(rules, "regression rules")
    for rule in rules:
        _regression_rule(rule)
    modes = sorted({row["metadata"]["execution_mode"] for row in comparison["records"]
                    if row["metadata"]["execution_mode"] in ("simulated", "live")})
    results = []
    for mode in modes or [None]:
        for index, rule in enumerate(rules):
            pairs = [pair for pair in comparison["pairs"]
                     if pair["execution_mode"] == mode and pair["split"] == "held_out"
                     and (rule["scope"] == "overall" or pair["category"] == rule["category"])]
            row = {"rule_index": index, "rule": rule, "execution_mode": mode,
                   "matched_pairs": len(pairs), "status": "inconclusive",
                   "baseline": None, "candidate": None, "regression": None, "reason": None}
            if len(pairs) < rule["minimum_pairs"]:
                row["reason"] = "Insufficient held-out matched pairs"
            else:
                baseline = aggregate_attempts([pair["baseline"] for pair in pairs])
                candidate = aggregate_attempts([pair["candidate"] for pair in pairs])
                before, before_scope = _regression_value(baseline, rule)
                after, after_scope = _regression_value(candidate, rule)
                row.update(baseline=before, candidate=after)
                if before is None or after is None or before_scope != after_scope:
                    row["reason"] = "Incomplete metric/verdict coverage, incompatible scope or undefined ratio"
                elif rule["mode"] == "relative" and before == 0:
                    row["reason"] = "Relative regression has zero baseline"
                else:
                    delta = _finite(after - before)
                    if rule["direction"] == "higher_better":
                        delta = -delta
                    if rule["mode"] == "relative":
                        delta = _finite(delta / abs(before))
                    bound = rule["maximum_regression"]
                    exceeds_bound = delta > bound and not math.isclose(
                        delta, bound, rel_tol=1e-12, abs_tol=0.0,
                    )
                    row.update(regression=delta, status=(
                        "fail" if exceeds_bound else "pass"
                    ))
            results.append(row)
    statuses = {row["status"] for row in results}
    status = "fail" if "fail" in statuses else (
        "inconclusive" if "inconclusive" in statuses or not results else "pass"
    )
    return {"status": status, "results": results, "split": "held_out"}


# CLI inputs are explicit files. Only manifest references are resolved relative
# to the manifest directory; receipt strings and source-report paths stay inert.
def _fields(value, required, optional=(), *, versioned=False):
    _object(value, "input object")
    required, optional = set(required), set(optional)
    if versioned:
        required.add("schema_version")
        if type(value.get("schema_version")) is not int or value["schema_version"] != 1:
            raise ValidationError("Unsupported input schema version")
    if not required <= value.keys() or value.keys() - required - optional:
        raise ValidationError("Missing or unsupported input fields")
    return value


def _local_reference(root, reference, budget, *, report=False):
    _fields(reference, {"path", "raw_file_sha256"}, {"pointer", "report_sha256"})
    relative = Path(_text(reference["path"], "reference path"))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ValidationError("Manifest reference must remain inside its directory")
    path = root
    for component in relative.parts:
        path = path / component
        if path.is_symlink():
            raise ValidationError("Manifest references cannot traverse symlinks")
    if not path.resolve().is_relative_to(root):
        raise ValidationError("Manifest reference escapes its directory")
    value, raw_digest = read_json(path, budget=budget)
    if raw_digest != _sha256(reference["raw_file_sha256"]):
        raise ValidationError("Reference raw digest mismatch")
    pointer = reference.get("pointer", "")
    value = select_pointer(value, pointer)
    if report and "report_sha256" not in reference:
        raise ValidationError("Report reference requires canonical report digest")
    if ("report_sha256" in reference
            and canonical_digest(value) != _sha256(reference["report_sha256"])):
        raise ValidationError("Reference canonical digest mismatch")
    return value, raw_digest, pointer


def _sidecar(value):
    _fields(value, {"metadata"}, {
        "attempt_id", "snapshot_id", "acceptance_contract", "observations",
        "observers", "measurements",
    }, versioned=True)
    _metadata(value["metadata"])
    for name in ("attempt_id", "snapshot_id"):
        if name in value:
            _text(value[name], name)
    return value


def _apply_measurements(record, sidecar):
    """Validate declared observer measurements; never infer prices or intervals.

    Every row explicitly declares full/partial coverage and exact attempt/report
    binding. Scope comes from the adapter, preventing a worker sum being renamed
    wall time. Supplied observers and scopes remain unauthenticated declarations.
    """
    roles = _observer_roles(sidecar.get("observers", []))
    rows = _array(sidecar.get("measurements", []), "measurements")
    if len(rows) > MAX_OBSERVATIONS:
        raise ValidationError("Measurement capacity exceeded")
    seen = set()
    for row in rows:
        _fields(row, {
            "metric", "value", "unit", "completeness", "attempt_id",
            "report_sha256", "producer_id", "source_receipt",
        })
        name = _text(row["metric"], "measurement metric")
        if name not in record["metrics"] or name in seen:
            raise ValidationError("Unsupported or duplicate measurement metric")
        seen.add(name)
        if (row["attempt_id"] != record["attempt_id"]
                or _sha256(row["report_sha256"]) != record["source"]["report_sha256"]):
            raise ValidationError("Measurement binding mismatch")
        producer = _text(row["producer_id"], "measurement producer")
        if roles.get(producer) not in ("external_observer", "coordinator"):
            raise ValidationError("Measurement requires a declared non-agent observer")
        receipt = _fields(row["source_receipt"], {"reference", "sha256"})
        _text(receipt["reference"], "measurement receipt reference")
        _sha256(receipt["sha256"])
        if row["completeness"] not in ("complete", "partial", "unknown", "invalid"):
            raise ValidationError("Invalid measurement completeness")
        metric = record["metrics"][name]
        unit = _text(row["unit"], "measurement unit")
        if name != "total_cost" and unit != metric["unit"]:
            raise ValidationError("Measurement unit mismatch")
        if name == "total_cost" and unit == "unknown":
            raise ValidationError("Cost measurements require an explicit currency unit")
        status = row["completeness"]
        value = row["value"] if status in ("complete", "partial") else None
        measured = _metric(
            value, unit=unit, scope=metric["scope"],
            digest=record["source"]["report_sha256"], completeness=status,
            count=unit in ("count", "tokens"),
            mode=record["metadata"]["execution_mode"],
            reason="Supplied observer measurement; identity and coverage are not authenticated",
        )
        measured["provenance"].update(
            producer_id=producer, source_receipt=receipt,
            kind=("simulated" if record["metadata"]["execution_mode"] == "simulated"
                  else "observer_measurement"),
        )
        record["metrics"][name] = measured
        if measured["completeness"] == "invalid":
            record["diagnostics"].append("Invalid optional measurement: " + name)
    return record


def _normalize_sidecar(run, sidecar, *, workflow=None, attempt_id=None,
                       snapshot_id=None, raw_digest=None, pointer="", contract=None):
    sidecar = _sidecar(sidecar)
    for name, identity in (("attempt_id", attempt_id), ("snapshot_id", snapshot_id)):
        if identity is not None and name in sidecar and sidecar[name] != identity:
            raise ValidationError("Sidecar identity conflicts with manifest")
    if contract is not None and "acceptance_contract" in sidecar:
        supplied = validate_acceptance_contract(sidecar["acceptance_contract"])
        if supplied != contract:
            raise ValidationError("Sidecar contract conflicts with scenario")
    record = normalize_report(
        run, workflow=workflow, metadata=sidecar["metadata"],
        attempt_id=attempt_id if attempt_id is not None else sidecar.get("attempt_id"),
        snapshot_id=snapshot_id if snapshot_id is not None else sidecar.get("snapshot_id"),
        raw_file_sha256=raw_digest, pointer=pointer,
        acceptance_contract=contract if contract is not None else sidecar.get("acceptance_contract"),
        observations=sidecar.get("observations"), observers=sidecar.get("observers"),
    )
    return _apply_measurements(record, sidecar)


def load_manifest(path, *, budget=None):
    """Load v1 scenarios/contracts and digest-bound report/sidecar references.

    Contracts are keyed by contract_id. Scenarios contain scenario_id, category,
    split and contract_id. Attempts contain attempt_id, scenario_id, workflow,
    report and sidecar references, plus optional snapshot_id. The top-level
    selections map resolves resumed snapshots using select_attempts semantics.
    No reference is opened except the explicitly declared report and sidecar.
    """
    budget = budget if budget is not None else InputBudget()
    manifest, _ = read_json(path, budget=budget)
    _fields(manifest, {
        "suite_id", "suite_version", "scenarios", "contracts", "attempts", "comparison",
    }, {"selections", "regression", "expectations"}, versioned=True)
    _text(manifest["suite_id"], "suite_id")
    _text(manifest["suite_version"], "suite_version")
    contracts = {}
    for identity, contract in _object(manifest["contracts"], "contracts").items():
        contract = validate_acceptance_contract(contract)
        if contract is None or contract["contract_id"] != identity or not contract["requirements"]:
            raise ValidationError("Scenario contracts require matching IDs and nonempty requirements")
        contracts[identity] = contract
    scenarios = {}
    for scenario in _array(manifest["scenarios"], "scenarios"):
        _fields(scenario, {"scenario_id", "category", "split", "contract_id"})
        identity = _text(scenario["scenario_id"], "scenario_id")
        _text(scenario["category"], "scenario category")
        if identity in scenarios or scenario["split"] not in ("development", "held_out"):
            raise ValidationError("Duplicate scenario or invalid split")
        if _text(scenario["contract_id"], "scenario contract") not in contracts:
            raise ValidationError("Unknown scenario contract")
        scenarios[identity] = scenario
    attempts = _array(manifest["attempts"], "attempts")
    if not scenarios or not attempts or len(attempts) > MAX_ATTEMPTS:
        raise ValidationError("Manifest requires bounded nonempty scenarios and attempts")
    _comparison_spec(manifest["comparison"])
    for rule in _array(manifest.get("regression", []), "regression rules"):
        _regression_rule(rule)
    root = Path(path).resolve().parent
    records = []
    for attempt in attempts:
        _fields(attempt, {"attempt_id", "scenario_id", "workflow", "report", "sidecar"},
                {"snapshot_id"})
        identity = _text(attempt["attempt_id"], "attempt_id")
        scenario_id = _text(attempt["scenario_id"], "attempt scenario")
        if scenario_id not in scenarios or attempt["workflow"] not in ("linear", "tracked"):
            raise ValidationError("Unknown attempt scenario or workflow")
        budget.reserve_attempt()
        run, raw_digest, pointer = _local_reference(root, attempt["report"], budget, report=True)
        sidecar, _, _ = _local_reference(root, attempt["sidecar"], budget)
        _sidecar(sidecar)
        scenario = scenarios[scenario_id]
        if any(sidecar["metadata"].get(field) != scenario[field]
               for field in ("scenario_id", "category", "split")):
            raise ValidationError("Attempt metadata conflicts with fixed scenario")
        records.append(_normalize_sidecar(
            run, sidecar, workflow=attempt["workflow"], attempt_id=identity,
            snapshot_id=attempt.get("snapshot_id"), raw_digest=raw_digest, pointer=pointer,
            contract=contracts[scenario["contract_id"]],
        ))
    records = select_attempts(records, selections=manifest.get("selections"))
    expectations = _array(manifest.get("expectations", []), "seed expectations")
    known = {row["attempt_id"] for row in records}
    seen = set()
    for expected in expectations:
        _fields(expected, {"attempt_id", "acceptance"}, {"workflow_status"})
        identity = _text(expected["attempt_id"], "expected attempt")
        if identity not in known or identity in seen:
            raise ValidationError("Unknown or duplicate expected attempt")
        seen.add(identity)
        if expected["acceptance"] is not None and type(expected["acceptance"]) is not bool:
            raise ValidationError("Expected acceptance must be boolean or null")
        if "workflow_status" in expected:
            _text(expected["workflow_status"], "expected workflow status")
    return manifest, records


def _manifest_result(path, *, benchmark=False, regression=False):
    manifest, records = load_manifest(path)
    comparison = compare_attempts(records, manifest["comparison"])
    result = {
        "suite_id": manifest["suite_id"], "suite_version": manifest["suite_version"],
        "comparison": comparison,
        "scenario_coverage": [
            {**scenario, "selected_attempts": sum(
                row["metadata"]["scenario_id"] == scenario["scenario_id"] for row in records
            )} for scenario in manifest["scenarios"]
        ],
    }
    code = 0
    if regression:
        rules = manifest.get("regression", [])
        if not rules:
            raise ValidationError("Requested regression requires nonempty rules")
        result["regression"] = evaluate_regressions(comparison, rules)
        code = {"pass": 0, "fail": 1, "inconclusive": 3}[result["regression"]["status"]]
    if benchmark:
        expectations = manifest.get("expectations", [])
        if {row["attempt_id"] for row in expectations} != {row["attempt_id"] for row in records}:
            raise ValidationError("Benchmark requires one expectation per selected attempt")
        if any(row["metadata"]["execution_mode"] != "simulated" for row in records):
            raise ValidationError("Seed benchmark replay requires explicitly simulated attempts")
        indexed = {row["attempt_id"]: row for row in records}
        failures = [expected["attempt_id"] for expected in expectations if any(
            indexed[expected["attempt_id"]][field] != value
            for field, value in expected.items() if field != "attempt_id"
        )]
        result["seed_expectations"] = {
            "checked": len(expectations), "failed_attempt_ids": failures,
            "status": "fail" if failures else "pass",
        }
        result["execution"] = "offline import replay; no workflows or commands executed"
        if failures:
            code = 1
    return result, code


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's usual error embeds untrusted argument values in output.
        raise ValidationError("Invalid command arguments")


def _parser():
    parser = _ArgumentParser(description="Read-only offline workflow evaluation", add_help=False)
    parser.add_argument("--help", action="store_true")
    commands = parser.add_subparsers(dest="command", parser_class=_ArgumentParser)
    evaluate = commands.add_parser("evaluate", add_help=False)
    evaluate.add_argument("--report", required=True)
    evaluate.add_argument("--metadata", required=True)
    evaluate.add_argument("--workflow", choices=("linear", "tracked"))
    evaluate.add_argument("--pointer", default="")
    for name in ("compare", "benchmark"):
        command = commands.add_parser(name, add_help=False)
        command.add_argument("--manifest", required=True)
        command.add_argument("--regression", action="store_true")
    return parser


def _human_summary(result):
    if "error" in result:
        return "Invalid offline evaluation input (exit 2)."
    if "record" in result:
        row = result["record"]
        verdict = {True: "verified", False: "failed", None: "unknown"}[row["acceptance"]]
        return f"Acceptance {verdict}; workflow {row['source']['workflow']}; supplied evidence only."
    if "comparison" in result:
        comparison = result["comparison"]
        counts = [f"{comparison['selected_attempts']} attempts", f"{comparison['matched_pairs']} matched pairs",
                  f"{len(comparison['unmatched'])} unmatched"]
        for mode, cohort in comparison["cohorts"].items():
            for arm in ("baseline", "candidate"):
                summary = cohort["all_attempts"][arm]
                counts.append(f"{mode} {arm} successes {summary['verified_successes']}/{summary['attempts']}")
        if "regression" in result:
            counts.append("regression " + result["regression"]["status"])
        if "seed_expectations" in result:
            counts.append("seed expectations " + result["seed_expectations"]["status"])
        return "; ".join(counts) + ". Observational labels; no live improvement established."
    return "Offline CLI help; no evaluation performed."


def main(argv=None):
    """Emit one JSON object on stdout, a bounded summary on stderr; return 0/1/2/3.

    0 valid input, 1 failed requested assertions, 2 invalid input, 3 requested
    regression inconclusive. False/unknown acceptance alone still returns 0.
    Commands are evaluate --report FILE --metadata FILE [--workflow WORKFLOW]
    [--pointer POINTER], and compare|benchmark --manifest FILE [--regression].
    Metadata files are v1 sidecars. Manifest references require path and
    raw_file_sha256; report references also require report_sha256 and may include
    an RFC 6901 pointer. This interface has no execution or approval switches.
    """
    try:
        parser = _parser()
        args = parser.parse_args(argv)
        if args.help:
            result, code = {"help": parser.format_help()}, 0
        elif args.command == "evaluate":
            budget = InputBudget()
            sidecar, _ = read_json(args.metadata, budget=budget)
            budget.reserve_attempt()
            bundle, raw_digest = read_json(args.report, budget=budget)
            record = _normalize_sidecar(
                select_pointer(bundle, args.pointer), sidecar, workflow=args.workflow,
                raw_digest=raw_digest, pointer=args.pointer,
            )
            result, code = {"record": record}, 0
        elif args.command in ("compare", "benchmark"):
            result, code = _manifest_result(
                args.manifest, benchmark=args.command == "benchmark", regression=args.regression,
            )
        else:
            raise ValidationError("An offline subcommand is required")
        result = {"schema_version": 1, "command": args.command, **result, "exit_code": code}
        # Validate/encode before printing so errors cannot leave partial JSON.
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
    except (ValidationError, OSError, ValueError, TypeError, RecursionError, OverflowError):
        code = 2
        result = {"schema_version": 1, "exit_code": code, "error": {
            "type": "invalid_input", "message": "Invalid, unsupported or over-capacity offline input",
        }}
        encoded = json.dumps(result)
    print(encoded)
    print(_human_summary(result), file=sys.stderr)
    if "record" in result:
        for diagnostic in result["record"]["diagnostics"][:20]:
            print(diagnostic, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
