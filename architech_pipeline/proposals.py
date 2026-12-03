"""Expand compact text proposals against immutable, hash-verified source files."""

import hashlib

from .evidence import _read_bytes, _safe_target
from .guardrails import IMPLEMENTATION_RULES
from .tracker import validate_path

IMPLEMENTATION_INSTRUCTIONS = (
    "Implement ONLY this approved work item. Return {changes:[...],summary:string}. "
    "Use compact edits for existing large files; never repeat unchanged artwork arrays. "
    "Each change is exactly one of: {path,content:string|null} for new/small files or deletion; "
    "{path,base_sha256,edits:[{old:string,new:string}]} for an existing file; "
    "{path,base_sha256:string|null,source,source_sha256,edits:[{old:string,new:string}]} "
    "for an approved frozen-source import. Hashes come from file_catalog. base_sha256 is "
    "the original destination hash, or null only when an import destination does not exist. "
    "source is an exact catalog path authorized by approved_file_operations. copy_text requires "
    "edits:[]; adapt_text permits only the approved metadata changes. Each old literal must be "
    "nonempty and occur exactly once at its sequential edit step. Include enough unchanged context "
    "to disambiguate. No fuzzy matching, line-number edits or shell patches. New files need complete "
    "UTF-8 text unless imported from an approved frozen source. Return the entire coherent work-item "
    "proposal, mixing formats as needed, without empty changes or truncation. Only exact allowed_paths "
    "may change. No shell effects, credentials, Git or claims about executed tests. The coordinator "
    "expands and validates every proposal before applying any file effects. "
    + IMPLEMENTATION_RULES
)


def expand_changes(changes, allowed_paths, candidate, view, catalog, operations):
    if not isinstance(changes, list) or not changes:
        raise ValueError("Implementation returned no file changes")
    approved = set(allowed_paths)
    seen, expanded = set(), []
    for change in changes:
        if not isinstance(change, dict):
            raise TypeError("Each change must be an object")
        path = validate_path(change.get("path"))
        if path not in approved or path in seen:
            raise ValueError(f"Unapproved or duplicate file: {path}")
        seen.add(path)
        if set(change) == {"path", "content"}:
            if change["content"] is not None and not isinstance(change["content"], str):
                raise ValueError("File content must be text or null")
            expanded.append(dict(change))
            continue
        imported = "source" in change
        expected = {"path", "base_sha256", "edits"}
        if imported:
            expected |= {"source", "source_sha256"}
        if set(change) != expected:
            raise ValueError("Invalid compact change fields")
        base = candidate["files"].get(path)
        if change["base_sha256"] != (base["sha256"] if base else None):
            raise ValueError(f"Destination preimage hash mismatch: {path}")
        if not imported and base is None:
            raise ValueError("Edits require an existing destination")
        source = validate_path(change["source"]) if imported else path
        entry = catalog.get(source)
        if not entry or entry["kind"] != "text":
            raise ValueError("Compact changes require a cataloged text source")
        if imported:
            permission = next(
                (
                    op
                    for op in operations
                    if op["source"] == source
                    and op["destination"] == path
                    and op["action"] in {"copy_text", "adapt_text"}
                ),
                None,
            )
            if not permission:
                raise ValueError("Frozen-source import is not in the approved manifest")
            if permission["action"] == "copy_text" and change["edits"] != []:
                raise ValueError("copy_text cannot alter its frozen source")
        required_hash = change["source_sha256"] if imported else change["base_sha256"]
        raw, _ = _read_bytes(_safe_target(view, source))
        if (
            hashlib.sha256(raw).hexdigest() != required_hash
            or entry["sha256"] != required_hash
        ):
            raise ValueError("Frozen source hash mismatch")
        text = raw.decode("utf-8")
        if not isinstance(change["edits"], list) or (
            not imported and not change["edits"]
        ):
            raise ValueError(
                "Edits must be an array; existing files require at least one edit"
            )
        for edit in change["edits"]:
            if (
                not isinstance(edit, dict)
                or set(edit) != {"old", "new"}
                or not isinstance(edit["old"], str)
                or not edit["old"]
                or not isinstance(edit["new"], str)
            ):
                raise ValueError("Literal edits require nonempty old and string new")
            if text.count(edit["old"]) != 1:
                raise ValueError(f"Edit must match exactly once: {path}")
            text = text.replace(edit["old"], edit["new"], 1)
        expanded.append({"path": path, "content": text})
    return expanded
