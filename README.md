# Devloop: verifiable AI development workflows

Devloop coordinates AI-assisted code changes around an explicit plan, human approval,
executable checks, and bounded repairs. Devloop Max adds durable state and independent
reviews so a multi-step change can pause, resume, and retain its verification evidence.

The main idea: **an agent saying “done” is not evidence that a task passed.**
The coordinator tracks what was approved, which files changed, and which checks support
the result. It preserves unknown and pending outcomes instead of counting them as success.

## Choose a workflow

| Command | Use it for | Execution |
| --- | --- | --- |
| `devloop` | A small, linear change | Plan → approval → implementation → checks → bounded repair |
| `devloop-max` | Dependent tasks needing review and recovery | Reviewed plan → approval → task tracker → implementation and independent reviews → final verification |

Max executes work items in dependency order, one at a time. Read-only workers propose
changes; the coordinator validates and applies approved paths. SQLite records task state,
effect receipts, and restart information; LangGraph coordinates workflow transitions.

## Install

Requires **Python 3.11+**. Run these commands from a checkout:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
devloop --help
devloop-max --help
```

Supported platforms are POSIX systems: local verification runs on macOS, and CI
targets Linux. The commands below assume a POSIX shell. Windows runtime support
is unverified; file-safety checks rely on POSIX facilities such as `O_NOFOLLOW`.

## Try the evidence evaluator without an API key

From the repository root, with the environment active:

```bash
python -m tools.devloop_evaluation benchmark --manifest examples/evaluation/manifest.json
python -m tools.devloop_evaluation compare --manifest examples/evaluation/manifest.json
```

The benchmark checks 42 **simulated** attempts across seven scenarios: completion,
repair, bounded failure, timeout, resume, human gates, and acceptance mismatch.
Expected failures and unknowns are part of a passing fixture replay. These commands
do not invoke a model, execute recorded commands, or publish changes. JSON goes to
stdout and a short summary to stderr. The fixtures demonstrate evaluator behavior,
not improved performance on live coding tasks.

## Run a real task

Install and authenticate the Codex CLI separately, then activate this environment
and change to a **trusted target project**. Copy and adapt
[`examples/python.copilot-pipeline.toml`](examples/python.copilot-pipeline.toml)
as that project's `.copilot-pipeline.toml`; configure its actual test/build commands.
For firmware, see the [PlatformIO example](examples/firmware.copilot-pipeline.toml).

```bash
cd /path/to/target-project
devloop "Add input validation with regression tests"
# Or choose the durable workflow:
devloop-max --profile review "Implement a feature with dependent work items"
```

Both commands default to Codex and use its existing login and configured model.
The optional OpenAI backend requires `pip install -e '.[openai]'` from this checkout,
`OPENAI_API_KEY`, and `--backend openai`. Calls consume your provider allowance.
Review the proposed plan and type `Approved` only when it matches your intent.

```bash
devloop-max --list-runs
devloop-max --progress RUN_ID
devloop-max --resume RUN_ID
```

Baseline checks run before plan approval. Generated code and configured commands
execute locally; scope checks are **not an OS sandbox**. Use an isolated working copy
for unfamiliar projects. Run records can contain source and command output and should
remain private. PR publication is opt-in and produces a draft; it does not merge it.

## What to inspect

| Area | Implementation | Engineering question |
| --- | --- | --- |
| Orchestration | [`graph.py`](architech_pipeline/graph.py), [`planning.py`](architech_pipeline/planning.py) | How do approvals and dependencies constrain execution? |
| Recovery | [`storage.py`](architech_pipeline/storage.py), [`persistence.py`](architech_pipeline/persistence.py) | How are effects reconciled after interruption? |
| Review and scope | [`reviews.py`](architech_pipeline/reviews.py), [`guardrails.py`](architech_pipeline/guardrails.py) | What evidence supports acceptance? |
| Evaluation | [`devloop_evaluation.py`](tools/devloop_evaluation.py), [`examples/evaluation`](examples/evaluation) | How are failure, unknown, and measured outcomes kept distinct? |

## Development

```bash
python -m pytest -q
ruff check .
python -m pip wheel --no-deps . --wheel-dir dist
```

Tests use simulated providers with real local subprocess, Git, SQLite, restart, and
interrupted-write checks. They do not establish live model quality or hardware
correctness. Optional TypeSafe/Jev advice defaults off and has no proven speed or
cost benefit.

- [Full usage, recovery, evaluation contracts, and limits](docs/usage.md)
- [Reusable agent skills](skills/): replace checkout placeholders with your installation.
- [Contribution guide](CONTRIBUTING.md)

Source availability does not by itself grant a reuse license; a project license
has not yet been selected.
