"""Cheap deterministic scheduling and narrowly scoped semantic cache identities."""

import hashlib
import json
import os
import platform
import re
import sys


def environment_identity():
    # Values (including credentials) never enter a report or prompt. A changed
    # environment invalidates reuse rather than guessing which variable matters.
    raw = json.dumps(dict(os.environ), sort_keys=True).encode()
    return {
        "environment_sha256": hashlib.sha256(raw).hexdigest(),
        "python": sys.version,
        "executable": sys.executable,
        "platform": platform.platform(),
    }


def semantic_payload(value):
    """Only execution duration is incidental; preserve all outputs and evidence.

    Do not strip timestamp-like fields in source, criteria, or arbitrary worker
    responses: those can be meaningful requirements. There is no cross-run cache.
    """
    if isinstance(value, dict):
        command_result = {
            "argv",
            "exit_code",
            "stdout",
            "stderr",
            "outcome",
        } <= value.keys()
        return {
            key: semantic_payload(item)
            for key, item in value.items()
            if not (command_result and key == "elapsed_seconds")
        }
    if isinstance(value, list):
        return [semantic_payload(item) for item in value]
    return value


def planning_recommendation(task, snapshot):
    risks = {
        "concurrency": r"\b(concurren\w*|threads?|race|deadlock)\b",
        "security": r"\b(security|auth\w*|permissions?|cryptograph\w*)\b",
        "migration": r"\b(migrat\w*|database schema|data loss)\b",
        "architecture": r"\b(architect\w*|cross[- ]cutting|public (api|interface))\b",
        "hardware": r"\b(firmware|hardware|interrupts?|esp32\w*)\b",
    }
    reasons = [
        name
        for name, pattern in risks.items()
        if re.search(pattern, task, re.IGNORECASE)
    ]
    if len(snapshot.get("files", {})) > 200:
        reasons.append("large repository; scope must be confirmed by planner")
    return {
        "recommended_mode": "full" if reasons else "lean",
        "reasons": reasons
        or ["No declared high-risk trigger; retain independent implementation reviews"],
        "authority": "advisory; frozen workflow settings govern execution",
    }


def validate_parallel_groups(groups, commands):
    if not isinstance(groups, list):
        raise TypeError("parallel_groups must be a list of command groups")
    known, seen = {tuple(c) for c in commands}, set()
    for group in groups:
        if not isinstance(group, list) or len(group) < 2:
            raise ValueError(
                "Each parallel group needs at least two independent commands"
            )
        for argv in group:
            if (
                not isinstance(argv, list)
                or not argv
                or any(not isinstance(a, str) for a in argv)
            ):
                raise ValueError("Parallel commands must be argument arrays")
            key = tuple(argv)
            if key not in known or key in seen:
                raise ValueError("Parallel groups require distinct configured commands")
            seen.add(key)
    return groups


def check_batches(specs, groups):
    """Only explicitly declared independent project commands may run together.

    Planned commands and undeclared build tools stay serial. A group is not an
    instruction to guess resource independence from a command's spelling.
    """
    remaining = {tuple(s["argv"]): s for s in specs}
    batches = []
    for spec in specs:
        key = tuple(spec["argv"])
        if key not in remaining:
            continue
        group = next((g for g in groups if any(tuple(a) == key for a in g)), [])
        keys = [tuple(a) for a in group if tuple(a) in remaining] if group else [key]
        batches.append([remaining.pop(k) for k in keys])
    return batches
