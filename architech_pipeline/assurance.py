"""Declared verification boundaries and lossless manual-check grouping."""

import re

KINDS = {"tested", "compiled", "simulated", "analyzed"}


def validate_boundaries(entries):
    if not isinstance(entries, list):
        raise TypeError("evidence must be a list")
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {
            "argv",
            "kind",
            "scope",
            "limitations",
        }:
            raise ValueError(
                "Evidence declarations need argv, kind, scope and limitations"
            )
        argv = entry["argv"]
        if (
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(a, str) or not a or "\x00" in a for a in argv)
        ):
            raise ValueError("Evidence argv must be nonempty strings")
        if tuple(argv) in seen or entry["kind"] not in KINDS:
            raise ValueError("Duplicate command or invalid evidence kind")
        seen.add(tuple(argv))
        for field in ("scope", "limitations"):
            if not isinstance(entry[field], list) or any(
                not isinstance(x, str) or not x.strip() for x in entry[field]
            ):
                raise ValueError("Evidence scope and limitations must be string lists")
        if not entry["scope"]:
            raise ValueError("Evidence must name its coverage boundary")
    return entries


def evidence_matrix(run):
    """Classify only explicit declarations; never infer coverage from command names."""
    declarations = {
        tuple(x["argv"]): x for x in run.get("verification", {}).get("evidence", [])
    }
    rows = []
    for result in run.get("verification_results", []):
        declaration = declarations.get(tuple(result["argv"]))
        current = result.get("candidate_id") == run.get("candidate", {}).get("id")
        success = result.get("outcome") == "passed" and current
        rows.append(
            {
                "argv": result["argv"],
                "kind": declaration["kind"] if declaration else "unclassified",
                "scope": declaration["scope"]
                if declaration
                else ["Command execution only; coverage boundary not declared"],
                "limitations": declaration["limitations"]
                if declaration
                else [
                    "No behavior, input, HTTP, concurrency or device coverage inferred"
                ],
                "outcome": result.get("outcome"),
                "current": current,
                "supports_declared_scope": success,
            }
        )
    return {
        "commands": rows,
        "unverified": run.get("verification", {}).get("unverified_boundaries", []),
        "manual": manual_groups(
            run.get("manual_checks", []),
            run.get("verification", {}).get("manual_groups", []),
        ),
        "note": "Declarations describe intended scope, not measured code coverage. Accepted baselines are not passing evidence.",
    }


def manual_groups(checks, declarations=()):
    """Group acknowledgments without dropping or semantically merging requirements."""
    unique = list(dict.fromkeys(checks))
    labels = {}
    for group in declarations:
        if (
            not isinstance(group, dict)
            or set(group) != {"kind", "checks"}
            or group["kind"] not in {"desktop", "device"}
            or not isinstance(group["checks"], list)
        ):
            raise ValueError("Manual groups require desktop/device kind and checks")
        for check in group["checks"]:
            if check not in checks or (
                check in labels and labels[check] != group["kind"]
            ):
                raise ValueError(
                    "Manual group references unknown or conflicting checks"
                )
            labels[check] = group["kind"]
    result = []
    for kind in ("desktop", "device"):
        members = [
            c
            for c in unique
            if labels.get(
                c,
                "device"
                if re.search(
                    "\\b(?:on (?:the )?(?:physical )?device|(?:observe|test|confirm|check) (?:the )?(?:physical )?device|physical (?:device|hardware)|pending until .*deploy\\w*|after deploy\\w*)\\b",
                    c,
                    re.IGNORECASE,
                )
                else "desktop",
            )
            == kind
        ]
        if members:
            result.append(
                {
                    "kind": kind,
                    "checks": members,
                    "owner": "developer",
                    "can_defer": kind == "device",
                }
            )
    return result
