# Contributing

Use Python 3.11+ and install `pip install -e '.[dev]'` in a virtual environment.
Run `python -m pytest -q` and `ruff check .` before proposing a change.

Keep changes focused on explicit approval, bounded execution, durable evidence,
and honest verification outcomes. Add regression tests for behavior changes,
especially restart, scope enforcement, and failure paths. Do not replace missing
measurements with inferred successes or benchmark claims.

Use synthetic fixtures. Do not commit credentials, saved user sessions, real project
snapshots, private plan proposals, or run databases. Configuration examples should
contain placeholders only. Report credential exposure privately to the repository
owner rather than posting the credential in an issue.

Preserve the evaluator's JSON schemas and documented exit codes. Changes to a public
contract should update documentation and tests together. See [the reference](docs/usage.md).
