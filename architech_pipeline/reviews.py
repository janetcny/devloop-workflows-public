"""Explicit review severity; informational notes never waive a blocker."""

import copy

from .discussion import validate_evidence_reference

REVIEW_INSTRUCTIONS = (
    "Independently assess this frozen candidate against the approved task and source evidence. "
    "Return {passed:boolean,findings:[{statement:string,blocking:boolean,evidence:[file paths or command identifiers]}]}. "
    "Every finding must explicitly set blocking: true for an unresolved defect, missing evidence or unmet "
    "acceptance criterion; false for an informational observation. Check real behavior and coverage. "
    "passed must equal the absence of blocking findings; passing reviews may contain informational findings. "
    "An evidence list may be empty only on a blocking finding reporting an unverified or missing-evidence concern; "
    "it never establishes that a defect is proven. Informational findings require citations. "
    "Missing evidence must produce a blocking finding and passed=false. When review_context is supplied, "
    "inspect its coordinator approval receipt and frozen approved_baseline files before claiming these are absent. "
    "Compare current source with those preimages for preservation requirements. Reassess previous_review objections "
    "against the added evidence; do not waive a genuine blocker or infer physical confirmation. "
    "This is automated review before the final manual gate. Human visual/physical confirmations listed "
    "in deferred_manual_checks remain pending at project end; do not require them to be falsely marked "
    "complete for an automated work item. Inspect any supplied AI render-inspection records and artifacts "
    "for mock-layout evidence, and fail if that automated evidence is actually insufficient. "
    "Flag concrete unapproved behavior, dependencies or unrelated infrastructure, with source evidence. "
    "A simpler alternative alone is not a blocker; optional improvements are follow-ups. "
    "When approved acceptance is satisfied, do not invent new requirements or demand another review round. Never edit files."
)


def validate_review(value, context):
    if (
        not isinstance(value, dict)
        or set(value) != {"passed", "findings"}
        or type(value["passed"]) is not bool
        or not isinstance(value["findings"], list)
    ):
        raise ValueError("Review must contain boolean passed and a findings list")
    for finding in value["findings"]:
        if (
            not isinstance(finding, dict)
            or set(finding) != {"statement", "blocking", "evidence"}
            or not isinstance(finding["statement"], str)
            or not finding["statement"].strip()
            or type(finding["blocking"]) is not bool
            or not isinstance(finding["evidence"], list)
            or (not finding["evidence"] and not finding["blocking"])
            or any(
                not isinstance(ref, str) or not ref.strip()
                for ref in finding["evidence"]
            )
        ):
            raise ValueError(
                "Review findings require a statement, boolean blocking and evidence"
            )
        for reference in finding["evidence"]:
            # Accept the documented "command: <argv>" spelling while preserving
            # the original citation. Command contents still match supplied evidence.
            canonical = (
                "command:" + reference[len("command:") :].strip()
                if reference.startswith("command:")
                else reference
            )
            entries = context.get("file_catalog", context.get("files", {}))
            directory = (
                canonical.removeprefix("repo:")
                .removeprefix("file:")
                .removeprefix("./")
                .rstrip("/")
            )
            if (
                directory
                and directory not in entries
                and any(path.startswith(directory + "/") for path in entries)
            ):
                continue  # A directory comparison is bounded to its supplied catalog children.
            validate_evidence_reference(canonical, context)
    if value["passed"] != (not any(f["blocking"] for f in value["findings"])):
        raise ValueError("Review passed must agree with its blocking findings")
    return copy.deepcopy(value)


def instructions_for(role):
    if role == "code_reviewer":
        responsibility = "Correctness reviewer: inspect production behavior, state transitions, failure/rollback paths, input validation and race boundaries. Every blocker must name a concrete counterexample or unverified failure scenario. Do not repeat acceptance bookkeeping."
    elif role == "acceptance_reviewer":
        responsibility = "Acceptance reviewer: trace each approved criterion to executable command/source evidence, mock evidence or a deferred manual gate. Identify uncovered scenarios precisely; a compile result is not an input/HTTP/concurrency test, a Python companion render is not production display execution, and reachability is not completion-time balance evidence. Cite specific criteria and evidence gaps. Do not repeat correctness findings as reassurance."
    else:
        raise ValueError("Unknown review responsibility")
    return REVIEW_INSTRUCTIONS + "\n\n" + responsibility
