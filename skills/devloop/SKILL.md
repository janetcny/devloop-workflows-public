---
name: devloop
description: Run the simple linear devloop workflow with planning, approval, building, testing, and bounded repair. For tracked tasks, independent reviews, and durable pause/resume, use devloop-max instead. Use for running the workflow, not editing its implementation.
---

# Devloop

Launch the existing simple linear pipeline; do not recreate its state machine in chat.
It runs plan → approval → build → test → bounded repair. The distinct
`devloop-max` skill runs the more complex tracked LangGraph coordinator.

## Locate the installation

- Command: `devloop`
- Environment: `/path/to/devloop-workflows/.venv`
- Usage and configuration: `/path/to/devloop-workflows/README.md`
- Example project settings: `/path/to/devloop-workflows/examples/`
- Maintained skill source: `/path/to/devloop-workflows/skills/devloop/`

Locate the installed command on PATH (for example, `command -v devloop`).
Replace `/path/to/devloop-workflows` below with the actual checkout path; never execute a placeholder path.
Read the README when configuring verification or handling an unfamiliar option.
Check that the interpreter and command exist before launching. If they are
missing, report the missing component rather than falling back to another tool
or silently installing a different pipeline.

## Choose the project and task

Use the project path the user specifies. When they identify the current project,
use its root. Resolve a project name against available local project folders;
ask only when the target or actual feature request remains ambiguous.

Use the selected working copy directly. Do not make a separate snapshot or Git
worktree unless requested. Inspect project instructions and preserve unrelated
uncommitted work. Pass the actual feature request as the pipeline task, rather
than passing the instruction to launch devloop; avoid nested pipeline runs.

Read `.copilot-pipeline.toml` from the target project. Preserve an existing
configuration. Without it, Python projects default to `ruff check .` and `pytest`.
For a different stack, use the project's documented test/build commands to
create suitable project settings within the requested task scope, and explain
the selected checks. Do not silently apply Python checks to firmware or other
stacks. Project baseline commands execute before plan approval; inspect them
before starting. Hardware uploads and observations belong to explicit developer
actions and manual checks, not automatic baseline commands.

## Keep preparation proportional

Before launch, state the first useful result, the few conditions that would
actually block it, and the preparation timebox. For optional preparation, use a
10-minute default unless the user or project specifies another limit. Report
preparation elapsed, actual trials started, and the next result-producing action;
test counts and readiness artifacts do not count as experiment progress.
For experiments, this applies until the first real trial starts, including work
inside the development controller; starting the controller does not end or reset
preparation. Carry the first useful result, permitted prerequisites and preparation
timebox into the task handed to the controller. At plan review, request a focused
revision if optional preparation displaces that result; preserve project-mandated
checks and require actual developer approval of the resulting contract.

For a pilot or diagnostic comparison, require a working execution path, relevant
correctness checks, and safe, available resources. Keep approximate measurements
explicitly labeled; do not add calibrated ranking, promotion, exhaustive controls,
or generalized audit infrastructure when those are outside the requested result.
If essential integration is missing, name that implementation gap and build the
smallest end-to-end path first. Do not let harness development grow silently.

Reuse recorded passing evidence when the relevant code, configuration and inputs
are unchanged. Run at most one bounded end-to-end smoke check for an unchanged
execution path; repeat only after a failure, a relevant change, or a real freshness
requirement such as a hardware reset. During repairs, prefer focused checks before
broader verification. Preserve all mandatory configured checks and reviews; do
not silently remove them, alter approval contracts, or reuse stale hardware health.

At the timebox, proceed to the smallest authorized real run if its requirements
are met. Otherwise report the concrete blocker, supporting evidence and smallest
remedy. Do not extend preparation by adding new optional prerequisites. Keep the
original experiment budget and approval gates; never reset a clock, waive a safety
check, or claim diagnostic results establish calibrated performance.

## Launch

Run in a persistent interactive terminal with the **target project as the working
directory**. Activate the shared environment so verification subprocesses can
find Ruff and pytest as well as the Python interpreter:

```bash
source /path/to/devloop-workflows/.venv/bin/activate
devloop \
  --backend codex "The user's actual feature request"
```

Use the terminal tool's working-directory argument for the target root. Pass the
task as one correctly shell-quoted argument; do not interpolate raw user text
into executable shell syntax. The default for this shortcut is `--backend codex`,
which reuses the user's saved ChatGPT CLI login and configured model. Respect an
explicit request for another supported backend. If authentication is missing,
explain `codex login`; do not read or copy authentication files.

The `devloop` command always runs the linear workflow, even when the target has
`.architech-pipeline.toml`. Do not select the tracked `simple` or `review` profiles
or add resume/tracker flags; those belong to `devloop-max`. Project verification
still comes from `.copilot-pipeline.toml`.

Do not add `--create-pr` or `--branch` unless the user requests a PR. PR mode
requires an initially clean working tree; do not commit or stash unrelated work
to satisfy that requirement. A plain pipeline run does not create or merge a PR.

## Follow the interactive run

Retain the terminal session identifier across messages. When the approval gate
appears, show the developer the plan and its effective verification commands,
baseline policy, and manual checks. Wait for their approval or revision feedback,
then forward it to the **same** running session. Never fabricate `Approved`, pipe
automatic yes responses, or restart the pipeline to deliver revision feedback.

For manual checks, forward `Passed` only after the developer confirms performing
and passing the check. Forward failures with their actual details. `Pending` or
cancellation must remain pending, without declaring success or creating a PR.

Let the script enforce its shared budget of three repair attempts. Report a
terminal failure rather than starting a fresh run to bypass the retry limit.
Summarize the final verification results, any accepted baseline failures, manual
check status, and JSON report path. Include the PR URL when PR creation was
explicitly enabled. Distinguish a live model run from tests with mocked responses.

## Keep the plan proportional

At approval, inspect the planning guardrail report alongside the plan. Each work
item should deliver a requested outcome or necessary verification; use existing
patterns and justify new dependencies or abstractions. Treat mechanical warnings
as prompts for judgment, not proof of a defect. Ask for a focused revision when
the plan introduces unrelated cleanup, speculative infrastructure, or unnecessary
fragmentation. Proposed design choices belong in the plan; missing facts that
prevent a responsible proposal need clarification. Preserve required checks.
Stop at the approved acceptance criteria; optional improvements are follow-ups.


## Show progress in the conversation

During an active run, relay the controller's progress card directly in commentary
at plan approval, implementation, verification/repair, manual gates and the final
result. Do not provide only a file link. Linear Devloop shows phase progress,
checks and repair count; it has no tracked task DAG or durable resume.

For “show progress”, “what changed?”, or “where did we pause?”, inspect the latest
printed state or run `devloop --progress /absolute/path/to/report.json` and render
the returned Markdown directly. `--progress-format json` and `mermaid` provide
structured inspection and a top-to-bottom phase overview. Reading a report does
not launch a model or resume execution. Its `.progress.md` sidecar is a projection.

Progress queries at an approval/manual gate do not approve anything or become
revision feedback; keep the same session. Show scope advisories, failing/accepted
checks and pending manual requirements honestly. A legacy plan without a scope
block lacks machine-enforced path/dependency guards; request a scoped revision
when those safeguards matter. Codex direct writes and terminal commands are
checked after execution: a scope violation halts with changes left for review,
not automatic rollback. Inactive chats do not receive automatic updates.
