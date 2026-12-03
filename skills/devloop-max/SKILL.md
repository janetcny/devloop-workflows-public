---
name: devloop-max
description: Run Devloop Max, the complex LangGraph development coordinator with a master plan, tracked dependent tasks, independent reviews, bounded repairs, and durable pause/resume. Use when the user requests devloop-max or its tracked workflow, not the simple linear devloop workflow or changes to the coordinator itself.
---

# Devloop Max

Launch the existing tracked LangGraph coordinator; do not recreate it in chat.
The default review workflow gathers independent planning assessments, synthesizes
a master plan for approval, then executes dependent work items with verification
and independent implementation reviews. Work items execute one at a time.

## Locate the installation

- Command: `devloop-max`
- Environment: `/path/to/devloop-workflows/.venv`
- Usage and configuration: `/path/to/devloop-workflows/README.md`
- Maintained skill source: `/path/to/devloop-workflows/skills/devloop-max/`

Locate the installed command on PATH (for example, `command -v devloop-max`).
Replace `/path/to/devloop-workflows` below with the actual checkout path; never execute a placeholder path.
Read the README for unfamiliar flags, recovery, assurance, or handoff operations.
Check that the command exists; report missing components without silently
installing or replacing the pipeline.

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

## Select and launch

Resolve the user's target project and actual feature request. Use its selected
working copy directly unless the user requests a separate worktree. Inspect
project instructions and preserve unrelated changes. Do not pass the instruction
to launch the workflow as its task or start nested runs.

Preserve `.architech-pipeline.toml` workflow settings and `.copilot-pipeline.toml`
verification settings. Inspect baseline commands before starting because they
execute before approval. Without verification settings, checks default to Ruff
and pytest; configure the target project's documented commands for other stacks.
Keep hardware uploads and observations as explicit manual checks.

Run in a persistent interactive terminal with the target project as cwd:

```bash
source /path/to/devloop-workflows/.venv/bin/activate
devloop-max --profile review --backend codex "The user's actual feature request"
```

Pass the request as one safely shell-quoted argument. Codex uses the saved
`codex login` and configured model. Respect explicit backend choices. The review
profile selects the complex workflow even if project settings select another
profile. Use the tracked `simple` profile only when requested; it skips pre-plan
discussion but retains task tracking and independent implementation reviews.
For the linear workflow, use `devloop`.

Do not enable `--create-pr` or `--branch` unless the user requests a PR. Do not
commit or stash unrelated work to satisfy publication prerequisites.

## Follow approval and execution

Retain the terminal session identifier. Present the proposed design, work items,
effective verification commands, baseline policy, and manual checks at the
approval gate. Wait for the developer's approval or revisions and forward their
response to that same session. Never fabricate `Approved` or pipe automatic yes
responses. Forward manual `Passed` only after the developer confirms the check.

Let the controller enforce its budgets, approved paths, and review blockers.
Do not start fresh runs to bypass exhausted budgets or an uncertain effect.
For interrupted or paused runs, use the printed `devloop-max --resume` command
with the saved run ID or directory. Resume uses frozen settings; omit task,
profile, backend, and publication flags. Inspect status without model calls:

```bash
devloop-max --status RUN_ID
devloop-max --list-runs
```

Report the run directory, master-plan and report paths, completed and blocked
items, verification results, manual checks, and exact resume command when work
remains. Distinguish real model runs from mocked tests. Include and attach any
PR created by an explicitly requested publication run; never merge it implicitly.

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
at approval, task completion, repair/blocker, plan revision, manual/delivery gate,
and final completion. Do not merely link a tracker file or wait for the user to
ask to open it. Use recorded state; never infer completion from elapsed time or
a model's claim. Keep updates concise when the displayed state has not changed.

For “show progress”, “what changed?”, or “where did we pause?”, run
`devloop-max --progress RUN` and render its Markdown directly in the reply. This
reads the checkpoint without model calls, source inspection, or a migration.
Use `--progress-format json` for structured inspection; when a graph is requested,
render `--progress-format mermaid` in a Mermaid block (top to bottom). The card
contains the dynamic task list; the phase graph is only an overview.

Keep the same terminal session and approval gate. Progress queries can also be
typed at a gate; they do not approve a plan or become revision feedback. Added
work remains proposed until approved. Show stable task IDs, changed denominators,
retired/revised tasks, verification freshness, outstanding manual/device checks,
and integration separately. Inactive chats do not receive automatic updates;
do not imply background monitoring or create a schedule without a request.
