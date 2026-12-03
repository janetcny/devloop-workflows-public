# Usage and workflow reference

[Project overview](../README.md)

## Install and start

Use Python 3.11 or newer. From this repository, install into your environment:

```bash
python -m pip install -e '.[dev]'
```

Activate the environment created in your checkout (replace the placeholder path):

```bash
source /path/to/devloop-workflows/.venv/bin/activate
cd /path/to/target-project
devloop "Describe a task for the simple linear workflow"
```

For the complex tracked workflow:

```bash
devloop-max --profile review "Describe the feature and its acceptance criteria"
```

Both commands default to Codex and reuse your saved `codex login`
subscription session and configured model. It consumes your Codex allowance.
For OpenAI, install `'.[openai]'`, set `OPENAI_API_KEY`, and pass
`--backend openai`; that backend uses `ChatOpenAI(model="gpt-4o")`.
Install each target project's own test/build dependencies separately.

Profiles:

- `review`: independent architect, investigator, test designer, and critical
  reviewer assessments, followed by bounded critique and plan synthesis.
- `simple`: skips the pre-plan discussion while keeping approval, task tracking,
  independent implementation reviews, and durable execution.
- `compat`: preserves the original linear workflow. It has no durable tracker.

`devloop` always selects the linear workflow, even when the target project has
`.architech-pipeline.toml`. Tracked profiles and resume/status flags belong to
`devloop-max`. Both workflows use `.copilot-pipeline.toml` for verification.
The tracked `simple` profile is a lighter Max workflow, not the linear `devloop`.

The original `copilot_pipeline.py` invocation stays in compatibility mode unless
you select `simple`/`review` or add `.architech-pipeline.toml` to the target
project. The installed `devloop-max` console command defaults to the tracked
review workflow (project workflow configuration can override its default).
`python -m architech_pipeline` provides the same tracked controller. Existing
tracked runs remain available through `devloop-max --resume`; no data needs moving.

## Keep preparation proportional

The skills timebox optional launch preparation to 10 minutes by default and
report preparation elapsed, actual trials started, and the next useful result.
For experiments, the policy applies through the first real trial, including work
inside the development controller. Carry the objective and preparation limits into
the task and plan review; starting the controller does not reset preparation.
Pilots use a working execution path, relevant correctness checks and safe
resources; approximate measurements stay labeled. Calibration, promotion and
additional audit infrastructure are separate work when the requested experiment
does not require them. Reuse valid evidence and repeat a smoke check only for a
failure, relevant input change or freshness requirement. At the timebox, launch
the smallest authorized real run or report a concrete blocker and remedy.
Existing mandatory checks, independent reviews, human approvals and hardware
safety requirements remain in force. These are skill instructions, not a new
controller timer or a waiver of the saved verification contract.

## Approved plan and task tracker

The planner proposes a technical design plus structured work items. Each item
has an ID, dependencies, exact writable paths, acceptance criteria, automated
checks, optional manual checks, and an implementation specialist. Invalid
cycles, unsafe paths, and missing acceptance verification block approval.
The terminal shows both the design and the actual verification contract. Type
exactly `Approved` to proceed; other feedback revises the plan.

Items execute **one at a time**, in dependency order. A read-only worker proposes
file contents; the coordinator validates and applies only approved paths. Each
item then runs project checks, its own acceptance checks, and two independent
reviews. Later items wait for their dependencies. Global acceptance commands
run after all items finish, so tests for future items need not exist during the
first item. Final verification runs all project, item, and global checks together.

Each run prints its directory, master-plan path, and exact resume command.
By default, artifacts live under `~/.local/state/devloop/runs/<run-id>/`:

- `master-plan.md`: progress, dependencies, attempts, evidence, blockers, current
  stage, and resume command.
- `report.json`: exported structured state.
- `checkpoint.sqlite3`: authoritative state/event history and effect receipts.
- `graph.sqlite`: LangGraph checkpoints and pending human interrupts.
- `views/`: source evidence supplied to read-only workers.
- `delivery/`: candidate-bound handoff packages; separate from target integration.

Frozen worker views contain every eligible captured file, including binary assets
and text omitted from the bounded inline prompt. `file_catalog` is the complete
verified manifest with content hashes and real text line counts. Inline text is
prioritized by file size so large generated assets do not starve smaller source
files for backends without file tools. Codex requests include the manifest and
read source directly from the frozen tree, avoiding duplicated inline source.
Their final serialized system/request input is capped at a conservative 256,000
characters/UTF-8 bytes. Larger context uses a private temporary JSON request file
with its path and content hash in the prompt; the complete task, peer feedback,
and error evidence remain available through read-only tools. The file is removed
when the worker call finishes. A separate hard preflight blocks oversized CLI
input before launching a process. Internal checkpoint history stays out of
planner inputs, and CLI errors retain bounded diagnostic tails rather than an
echo of the entire prompt. OpenAI workers
without file tools cannot cite omitted contents as observed evidence. File
citations use exact catalog paths with optional `:line`; command citations must
refer to supplied recorded results, not a worker's private shell transcript.

The master plan is generated. Editing its checkboxes does not control the run.
Keep the entire directory to preserve resumability. Reports and source views
contain project content and command output; keep them private as needed.

```bash
devloop-max --list-runs
devloop-max --status RUN_ID
devloop-max --resume RUN_ID
# Full run-directory paths work too:
devloop-max --resume /path/to/saved-run
```

Use `--pause-after-item` on a new run for a `Continue`/`Pause` gate after every
completed item. You can also type `Pause` at a human gate or press Ctrl-C.
Resume restores the plan, completed items, counters, and pending gate.
Completed file effects are reconciled rather than blindly repeated. Unknown
model-call outcomes block instead of silently repeating paid work; inspect the
receipt, then explicitly use `--resume RUN_ID --retry-worker HASH` to retry.
Consumed budgets remain consumed.

Resume rejects changed coordinator sources or frozen workflow settings. External
source edits invalidate the candidate and require replanning/reapproval. A saved
manual gate reruns automated verification before asking for fresh confirmation.
Run artifacts must be outside the target project. Only one Devloop run may write
a workspace at a time.

After an evidence/catalog bug fix, an initial discussion that failed before any
plan or file effects can be explicitly refreshed with:

```bash
devloop-max --resume /path/to/saved-run --refresh-planning
```

This narrow recovery revalidates evidence using the current coordinator while
preserving the original baseline, task, call receipts, and consumed budgets.
It rejects approved work, changed inputs, file effects, and uncertain model
operations. A recorded structured Codex `input_too_large` RPC rejection is a
definite failure before generation and can be refreshed, including older pending
receipts when their matching discussion diagnostic proves that exact rejection.
Generic connection errors cannot use this exception. The replacement plan still needs your approval. Ordinary resume
continues to enforce the saved coordinator fingerprint.

External plans, revisions, artwork and reference code must be explicitly
enumerated before reviewers can cite them. Supply `--evidence-manifest` on a new
run, or with `--resume ... --refresh-planning` before the first plan. The JSON
manifest has `schema_version: 1` and a `files` list; each file has a unique `id`,
an absolute `source` file path, a provenance `description`, and optionally
`expected_sha256` to reject changes between manifest creation and capture.
Directories, globs, credentials and symlinks are rejected. File sources are read
only and copied into an immutable run packet, cataloged as
`__context__/<id>/<filename>` in the frozen worker workspace. The current task
outranks an earlier proposal; attaching a document titled approved never approves
a newly synthesized implementation plan. External context cannot become a
writable task path.

Exhausted planning budgets are not reset on refresh. An operator may explicitly
extend the total allowance using `--extend-planning-calls N --extension-reason
"reason"` during an initial planning refresh. The ledger records the prior/new
limit, reason and consumed calls; repair and diagnosis budgets remain unchanged.
The refresh preflight requires enough remaining calls for initial assessments,
the configured first critique and synthesis. Use `--prepare-only` with that
refresh to freeze evidence and save the new allowance without authenticating or
calling a model. Then use ordinary `--resume` to start planning. The master plan
lists external provenance and budget extensions.

New workflows default to `workflow.critique_mode = "lean"`. This uses four
independent assessments, one critical review, at most one evidence-gathering
follow-up to the role owning an objection, and synthesis: six calls normally,
seven maximum. Unresolved dissent pauses the run instead of triggering more
rounds. Future implementation tests remain mandatory acceptance criteria rather
than prerequisites for approving a plan. `full` preserves the configurable
all-role critique rounds. On an initial refresh, `--planning-review-mode lean`
explicitly selects the lean flow and one critique round, recording the change.
Call counters include reserved attempts and known pre-generation rejections;
they are not billing telemetry.

The coordinator also records a deterministic planning recommendation. Declared
security, migration, concurrency, architecture, hardware, or large-repository
risks recommend `full`; other tasks recommend `lean`. This is advisory, shown
at approval and in the report. It does not override an explicitly configured or
frozen workflow, add a model call, or give Jev active routing authority. Select
`critique_mode = "full"` before starting when that review depth is appropriate.

Review consensus is separate from readiness to draft. Once the required reviews
are complete and valid, the coordinator synthesizes a proposal even when reviewers
request design choices or a new plan approval. Every blocking objection must have
an explicit response: a proposed decision tied to tracked tasks, future
verification, the developer approval gate, or a genuine missing-input question.
Original objections remain recorded; proposals do not count as resolved facts or
approval. Genuine planning-input blockers produce draft questions and prevent the
approval gate. Every supplied external file must appear in the draft's exact
import/preserve/reference/not-selected manifest; imports are bound to task paths.
Binary references are not written as UTF-8 or implicitly executed.

For an untouched older run stalled on otherwise complete reviews, use
`--resume RUN --synthesize-plan` to migrate directly to its reserved synthesis
call. It validates and reuses the saved evidence/reviews without starting another
discussion or extending/resetting any budget. `--prepare-only` can save that
handoff without calling a model. Only explicit developer approval of the resulting
plan can advance to implementation. Synthesis reservations are persisted before
dispatch and cached responses can be replayed without charging another slot.

Plans cannot authorize edits to their own verification/workflow configuration.
If that is your intended task, explicitly enumerate the file when starting,
for example `--allow-control-file .copilot-pipeline.toml`. Active verification
still uses the frozen original settings; changes take effect in a new run.
A running coordinator cannot rewrite its own executable sources; edit Devloop
through a separate implementation session and test it in subprocesses.

## Project-specific verification

Put `.copilot-pipeline.toml` in the **target project**. Without it, project
checks default to `ruff check .` and `pytest`. For example:

```toml
[verification]
commands = [
  ["pio", "test", "-e", "native"],
  ["pio", "run", "-e", "esp32s3"],
]
timeout_seconds = 900
baseline_policy = "require_clean"
manual_checks = ["Confirm the reward animation on the physical device."]
```

See `examples/python.copilot-pipeline.toml` and
`examples/firmware.copilot-pipeline.toml`. Commands are trusted argv arrays,
executed sequentially with captured stdout/stderr and a per-command timeout.
There is no implicit shell. Baseline commands run before planning. Empty
commands are allowed only with explicit manual checks. A plan adds acceptance
checks; it cannot remove project requirements. Duplicate commands run once,
with acceptance requirements taking precedence.

The approval contract selects `require_clean` (all checks pass) or
`allow_unchanged`. The latter permits only an existing project failure with exit
code 1 and byte-for-byte identical baseline stdout/stderr. It is recorded as an
accepted baseline, never as passed. Plan/item acceptance failures, missing
executables, timeouts, and other exit codes cannot be waived. Nondeterministic
output may prevent an unchanged failure from qualifying.

Failures first go to diagnosis: repair implementation, improve tests,
investigate, request environment/developer action, revise the plan, or stop.
There are at most **three shared repair attempts** across the whole tracked run,
plus bounded planning/diagnosis budgets. Replanning and resuming never reset
them. Scope changes require a newly approved plan. Missing tools and timeouts
request environment action rather than trigger blind code edits.

After final automated checks and reviews, manual checks accept `Passed`,
`Failed: details`, or `Pending`. Only you can confirm them. Failures go through
diagnosis and the shared repair budget. Pending checks block completion and PRs. Explicit device deferral can prepare a
handoff and leave `awaiting_device`; it never marks a manual requirement passed.
Any candidate change clears previous confirmations. Tests cannot establish that
a physical display or button works; perform the stated observation yourself.

Exit codes: 0 completed, 1 blocked/error, 2 paused or pending, 130 cancellation.

## Workflow settings and optional Jev observation

Copy `examples/review.architech-pipeline.toml` to the target project's
`.architech-pipeline.toml`. This separate versioned file controls the workflow
profile, concurrency (at most two read-only workers), critique rounds, budgets,
and model-call timeout. Verification stays in `.copilot-pipeline.toml`.

Decision mode defaults to `off`. Optional `shadow` mode records TypeSafe/Jev
advice on diagnosis decisions while deterministic policy retains authority.
Install `'.[typesafe]'` and configure its separate `TYPESAFE_API_KEY` to use it.
Devloop first checks the environment, then reads only `TYPESAFE_API_KEY` from
`~/.dsh/.env`, an optional user-local configuration file. It does
not execute that file or copy/export the token into project files, worker
environments, checkpoints, or reports. This fallback is used only for TypeSafe
calls; decision mode remains `off` until you select `shadow` in workflow settings.
Subscription login does not supply TypeSafe credentials. Advice errors are
recorded without bypassing any gate. Active Jev routing is unavailable until
evaluated on recorded scenarios; no speed/cost improvement has been established.
`architech_pipeline.evaluation` retains its existing offline API. The standalone
`tools.devloop_evaluation.py` adapter adds evidence-based evaluation and comparison
while leaving unmeasured cost/time metrics unknown.

## Offline workflow evaluation

Run the standalone module from this repository root with the project environment
active. It imports existing linear and tracked source exports, emits one version-1
JSON object on stdout and a concise human summary on stderr. There is no installed
evaluator entrypoint or evaluation subcommand under `architech_pipeline`.

```bash
python -m tools.devloop_evaluation --help
python -m tools.devloop_evaluation compare --manifest examples/evaluation/manifest.json
python -m tools.devloop_evaluation benchmark --manifest examples/evaluation/manifest.json
```

The last command is the ordinary seeded replay and should exit 0: seven scenarios
× two workflows × three repetitions = **42 selected attempts**, 21 matched pairs,
zero unmatched. The scenarios cover normal completion, repair, bounded failure,
tool timeout, interrupted/resumed execution, pending human gates and acceptance
mismatch. All 42 expected verdict/status assertions pass, including expected
failures and unknowns. Each arm has 9 successes, 9 failures and 3 unknowns out of
21 attempts. These are repeated simulated fixtures, not independent model runs.

Request held-out regression assertions separately:

```bash
python -m tools.devloop_evaluation benchmark --manifest examples/evaluation/manifest.json --regression
python -m tools.devloop_evaluation compare --manifest examples/evaluation/manifest.json --regression
```

Both commands should exit **3**, with regression `inconclusive`. There are six
development pairs and 15 held-out pairs; every category has three pairs. The
seed's overall and pending-human-gate success-rate rules are inconclusive because
acceptance coverage is incomplete. The other four held-out category rules pass.
All 42 seed expectations still pass under `benchmark --regression`. Do not turn
unknown gates into successes or remove them to obtain a green regression result.

To evaluate existing real exports, prepare one standalone version-1 metadata
sidecar per export, then use the appropriate workflow:

```bash
python -m tools.devloop_evaluation evaluate --report /data/evaluation/linear-report.json --metadata /data/evaluation/linear.metadata.json --workflow linear
python -m tools.devloop_evaluation evaluate --report /data/evaluation/tracked-report.json --metadata /data/evaluation/tracked.metadata.json --workflow tracked
```

These paths represent files collected by the operator. `--workflow` is optional
when the source signature is unambiguous. Linear exports are unversioned state
objects containing `task`, `pipeline_status` and `retry_count`; tracked exports
have source `schema_version: 1`, `task`, `pipeline_status`, `run_id` and `tasks`.
Use the linear CLI's JSON `--report` export or the tracked run directory's
`report.json`. Preserve each export before another save overwrites it. A derived
operator/assurance summary alone is not a source run export. The last linear
streamed report can remain available after interruption; it is not a durable
resume checkpoint.

`--pointer` selects one report from a bundle using an RFC 6901 JSON pointer;
`/exports/0` selects the first export, and the default empty pointer selects the
whole input. It supports no expressions or wildcards. `--metadata` takes one
sidecar object, not the whole bundled `sidecars.json`. For example, save the
following standalone simulated sidecar as `normal-linear.metadata.json`:

```json
{
  "schema_version": 1,
  "attempt_id": "0l1",
  "metadata": {
    "scenario_id": "normal_completion", "category": "normal_completion",
    "variant": "baseline", "repetition": 1, "split": "development",
    "execution_mode": "simulated", "model_version": "mock-v1",
    "prompt_version": "mock-v1", "code_version": "mock-v1",
    "environment_version": "mock-v1"
  },
  "acceptance_contract": {
    "schema_version": 1, "contract_id": "check",
    "requirements": [{"id": "check", "predicate": "check_pass", "argv": ["mock-check"]}]
  },
  "observers": [{"producer_id": "mock", "role": "external_observer"}],
  "observations": [{
    "requirement_id": "check", "producer_id": "mock", "evidence_kind": "check_pass",
    "attempt_id": "0l1",
    "report_sha256": "31ea29a369dfc176d7606621813a0affd9d1e4186d2adaf6de52d235466d555a",
    "observed": {"argv": ["mock-check"], "exit_code": 0, "outcome": "passed"},
    "source_receipt": {
      "reference": "simulated:observation",
      "sha256": "6adac544a608b98191a7d82bc12176d36f82342d3a4cec12ddb6f17b33cb5c4d"
    }
  }]
}
```

Then evaluate that seed report without executing its recorded check:

```bash
python -m tools.devloop_evaluation evaluate --report examples/evaluation/reports.json --metadata normal-linear.metadata.json --workflow linear --pointer /exports/0
```

The following complete version-1 comparison manifest selects one seed pair. Save
it beside the existing `reports.json` and `sidecars.json` when adapting examples;
the full repeatable manifest is `examples/evaluation/manifest.json`.

```json
{
  "schema_version": 1, "suite_id": "one-seed-pair", "suite_version": "1",
  "contracts": {
    "check": {"schema_version": 1, "contract_id": "check", "requirements": [
      {"id": "check", "predicate": "check_pass", "argv": ["mock-check"]}
    ]}
  },
  "scenarios": [{"scenario_id": "normal_completion", "category": "normal_completion", "split": "development", "contract_id": "check"}],
  "comparison": {
    "baseline": {"workflow": "linear", "variant": "baseline"},
    "candidate": {"workflow": "tracked", "variant": "candidate"},
    "treatment_dimensions": []
  },
  "attempts": [
    {
      "attempt_id": "0l1", "scenario_id": "normal_completion", "workflow": "linear",
      "report": {"path": "reports.json", "pointer": "/exports/0", "raw_file_sha256": "c5a0de7d7a3b9ad1d5c58d4171c6b728291ffb9f22a0df821a8c225cda04dbaa", "report_sha256": "31ea29a369dfc176d7606621813a0affd9d1e4186d2adaf6de52d235466d555a"},
      "sidecar": {"path": "sidecars.json", "pointer": "/exports/0", "raw_file_sha256": "23a0c02a30176903214aeab18c3683391edf2d2c035c52eaffa8156eacc0bb31"}
    },
    {
      "attempt_id": "0t1", "scenario_id": "normal_completion", "workflow": "tracked",
      "report": {"path": "reports.json", "pointer": "/exports/1", "raw_file_sha256": "c5a0de7d7a3b9ad1d5c58d4171c6b728291ffb9f22a0df821a8c225cda04dbaa", "report_sha256": "5aa564f1d5049bcb915e39faafc3cba8ff5d0f22dfd728830e4bf3861103da63"},
      "sidecar": {"path": "sidecars.json", "pointer": "/exports/3", "raw_file_sha256": "23a0c02a30176903214aeab18c3683391edf2d2c035c52eaffa8156eacc0bb31"}
    }
  ]
}
```

Manifest references are relative to the manifest directory. `raw_file_sha256`
is SHA-256 of the entire referenced file's original bytes, including whitespace.
`report_sha256` is SHA-256 of the selected report's canonical UTF-8 JSON: sorted
keys, compact separators, unescaped Unicode and no nonfinite numbers. The
adapter's `canonical_digest` implements this convention. An observation receipt's
`sha256` covers its canonical `observed` payload; `requirements_sha256`, when
supplied, covers the canonical requirements array. Changing a payload requires
updating its digest and any enclosing file digests. Digests bind content, not
observer identity or honesty. Measurement receipts carry a supplied digest and
opaque reference; their contents are not opened or independently authenticated.

Acceptance is separate from an agent declaring completion. A nonempty contract
can require `check_pass` with exact argv, `artifact_sha256` with a logical artifact
ID and expected hash, and `state_equals` with a pointer and expected JSON value.
All requirements need current supporting observations and the workflow and
tracked tasks must be completed for acceptance `true`. Explicit violations yield
`false`; missing evidence, unsupported predicates, waived or pending checks and
unfinished work cannot establish success. An accepted-baseline failure remains a
failed acceptance check. Inspect requirement reasons and verification scopes;
passing a declared predicate does not establish broader behavior or code coverage.

Observers declare roles `external_observer`, `coordinator` or `agent`. Agent
assertions cannot satisfy acceptance. Observations bind the requirement, producer,
attempt and canonical report digest, with optional candidate identity. Coordinator
check observations additionally require the current candidate and an identical
retained candidate-bound check receipt. Historical reports without candidate IDs
need external observations. Stale evidence cannot establish acceptance; invalid
receipt hashes or contradictory current evidence reject the input. The importer
cannot authenticate supplied observer roles or the underlying experiment. Report
argv, receipt references and artifact IDs are inert data: no imported command is
executed, no artifact is inspected and no referenced receipt path is followed.

Comparison JSON exposes selected attempts, matched pairs, unmatched reasons,
all-attempt summaries, matched-arm summaries and per-category results, separated
by simulated/live cohort. Success rate is verified successes divided by **all
selected attempts in that summary**, including failures and unknown/pending work.
Read `success_rate_denominator`, acceptance coverage and sample sizes together.
Complete total cost includes failed and unknown attempts; cost per success divides
that total by verified successes. It is unknown without full compatible cost
coverage or with zero successes. No provider pricing, subscription dollar cost,
token usage or request count is inferred. Reserved worker calls and retained
receipts are separate from measured provider requests; scheduled repairs are
separate from executed retries and confirmed failures/timeouts.

Each metric retains units, scope, provenance and complete/partial/unknown/invalid
coverage. Totals require complete compatible coverage. Means and p50/p95 use only
complete observations with compatible units/scopes; inspect `sample_count` even
when a percentile is present. Quantiles use nearest rank: sorted observation
`ceil(p * n)` (one-based); empty samples are unknown. Partial values contribute
only to labeled measured subtotals. The seed has 18 complete timing samples per
arm, three partial samples, p50 10 and p95 20 seconds, and unknown total wall time
and cost. These fixture values establish no live efficiency improvement.
End-to-end attempt wall time, active execution, human waiting, automated node
seconds, check batches and summed worker effort have distinct scopes. Parallel
worker durations cannot be added to obtain wall time. Human rescue/intervention,
mandatory plan approvals and manual confirmations are separate measurements.

For representative real tasks, define observable checks and expected artifacts
or state before collecting exports. Choose categories relevant to your projects,
fix development/held-out scenario membership in the manifest before tuning, and
record model, prompt, code and environment versions. Collect existing exports
and independent acceptance/measurement receipts without modifying their contents.
Use `execution_mode: "live"` only for actual runs. Give each fresh run a fresh
`attempt_id` and each independent repeat a positive `repetition`; pair equal
repetitions across arms. Re-labeling the same fixture is not a fresh live repeat.
For a resumed run, retain the same attempt identity, give snapshots distinct
`snapshot_id` values and explicitly select one using, for example,
`"selections": {"attempt-1": "resumed"}`. A selector may instead contain
`snapshot_id` and/or `report_sha256`. Ambiguous snapshots reject; cumulative
counters from snapshots are never added together.

Matching requires scenario, category, repetition, split, execution mode, acceptance
requirements and all non-treatment versions to agree. Each arm is identified by
workflow and variant. Declare intended version differences in
`comparison.treatment_dimensions`, using only `model_version`, `prompt_version`,
`code_version` or `environment_version`; all version labels must still be present.
Missing metadata or counterparts remain disclosed as unmatched, and duplicate
arm identities reject. Matched labels establish observational eligibility, not
experimental control. Use both all-attempt and matched results to avoid hiding
attrition. Compare orchestration overhead, reliability, measurement coverage and
human effort alongside latency and cost before choosing a workflow.

Optional manifest `regression` rules specify metric, statistic, overall/category
scope, direction, absolute/relative mode, maximum regression and minimum matched
pairs. Only held-out pairs satisfy these rules. Relative bounds are fractions
(`0.1` means 10%); insufficient pairs, unknown verdicts, incomplete metric coverage,
incompatible scopes or a zero relative baseline make a rule inconclusive.
`benchmark` additionally requires one expected acceptance/status entry per
selected attempt and permits only simulated inputs. Use `compare` for real data.

Inputs are bounded to 16 MiB per file, 64 MiB cumulative reads per invocation,
1,000 imported attempt entries, JSON depth 64, 100 requirements per contract and
1,000 observations or measurements per record. Repeated reference reads consume
the shared byte budget. Manifest references cannot be absolute, traverse `..` or
follow symlinks. Malformed UTF-8/JSON, duplicate keys, nonfinite numbers,
unsupported versions, bad bindings and capacity violations fail with a generic
JSON error rather than echoing imported content. Invalid optional telemetry may
instead remain explicitly invalid/unknown with diagnostics.

Exit codes are 0 for valid evaluation/replay or passing requested assertions,
1 for failed seed assertions or regression, 2 for invalid/unsupported/over-capacity
input, and 3 for inconclusive requested regression. False/unknown acceptance
alone does not make `evaluate` or ordinary `compare` fail. Help is also emitted
inside JSON on stdout; use the top-level `--help` shown above.

The evaluator never launches workflows, initializes models or approves gates.
Any future paid/live experiment must be explicitly started by the operator,
outside this development run, retaining ordinary plan approvals, budgets and
final manual confirmations. Offline fixtures and scripted-worker producer tests
validate behavior, not live model performance. Before final human inspection,
run the ordinary replay above and the project verification contract:

```bash
pytest tests/test_evaluation_cli.py tests/test_evaluation_benchmark.py tests/test_evaluation_producers.py
ruff check .
pytest
```

## Optional draft PR

Add `--create-pr --branch feature/your-change` when starting a new run. It
requires an initially clean Git root, an `origin` remote, and authenticated
`gh`. Only after all completion gates pass does the publisher create the branch,
stage approved changed paths, commit, push, and create a draft PR. It journals
external-effect intents and receipts; ambiguous outcomes block for reconciliation.
It never merges the PR. Keep the journal intact when resolving a blocked publish.

## Personal Codex skills

The installed skills live under `~/.codex/skills/devloop/` and
`~/.codex/skills/devloop-max/`; their maintained sources are
`skills/devloop/` and `skills/devloop-max/`. In Codex you can invoke:

```text
$devloop Add daily reward tracking to /path/to/target-project
$devloop-max Implement a reviewed multi-step feature in /path/to/project
```

`$devloop` launches the linear workflow. `$devloop-max` explicitly selects the
tracked review workflow. Personal skills are separate copies; keep them in sync
with the maintained source folders when updating this project.

## Development

```bash
ruff check .
python -m pytest -q
```

The suite uses simulated model responses and GitHub effects, with real local
subprocess, pytest, Git, SQLite restart, and interrupted-write tests. It does
not make paid provider calls or publish real PRs. Compatibility tests preserve
the original backends and verification behavior.

Generated code and configured tests execute with your local permissions. Source
views omit known credential/control paths. Binary assets and oversized text stay
in the frozen view while inline prompts are bounded. These exclusions and read-only workers do not provide complete secret or process
isolation. Use a trusted working copy and inspect the approved commands.

If synthesis returned a saved draft that needs a mechanical encoding or scheduling
correction, `--resume RUN --import-plan-proposal FILE` imports a separately audited,
unapproved operator proposal. The JSON contains `source_receipt`, a nonempty
`reason`, and the complete `proposal`. The receipt must identify the completed
saved synthesis response. The original provider result and all consumed call
counters remain unchanged; import cannot bypass missing factual evidence,
uncertain receipts, workspace drift, verification requirements or human approval.
Only untouched initial planning checkpoints qualify. `--prepare-only` imports
without invoking the graph. A successful proposal is consumed once; later user
feedback cannot silently replay it. Lossless `[program, [args...]]` encoding is
normalized to flat argv, with no shell parsing or argument removal.

Independent code and acceptance reviews use
`{passed: boolean, findings: [{statement, blocking: boolean, evidence: [...]}]}`.
Informational observations set `blocking=false`; defects, missing evidence and
unmet criteria set `blocking=true`. `passed` must agree with the absence of
blockers. Ambiguous legacy notes, invalid citations and contradictory responses
fail validation. Completed command results are durably saved before review;
an interrupted review reuses those results only for its unchanged candidate,
approval, task and verification contract. Returning to physical/manual review
still requires fresh automated checks.

An approved run blocked by the old review contract can be explicitly prepared
with `--resume RUN --recover-reviews MANIFEST --prepare-only`. The audited JSON
manifest specifies `reason`, `previous_fingerprint`, `candidate_id`, `task_id`,
`plan_digest` and `reviews`. The latter maps both reviewer roles to
`{receipt, result_digest, blocking: [boolean per original finding]}`. Original
provider responses remain immutable. Missing historical command output is
measured again and labeled as fresh evidence; it is never fabricated. Recovery
rejects drift, uncertain worker calls, pending file effects, altered approval
or contradictory severity classifications. It neither implements the next task
nor resets any budget. A subsequent ordinary resume reuses the audited receipts
without another review call for that candidate and task.

Implementation workers can mix full UTF-8 contents with compact, hash-bound
literal edits. An existing-file edit is
`{path, base_sha256, edits: [{old, new}]}`. Each nonempty `old` must match exactly
once at its sequential edit step. An approved frozen-text import is
`{path, base_sha256, source, source_sha256, edits: [...]}`; a new destination uses
`base_sha256: null`. Imports must match the approved file-operation manifest;
`copy_text` forbids edits. Source and destination hashes come from the frozen
file catalog. New/small files and deletion retain `{path, content}`. No shell
patch execution or fuzzy matching is used. The coordinator expands all changes
before any writes and saves the expanded intent for journal-safe replay.

For an approved run blocked specifically by a completed empty implementation
response, use `--resume RUN --recover-implementation MANIFEST --prepare-only`.
The JSON manifest contains `receipt`, `result_digest`, `previous_fingerprint`
and a nonempty `reason`. Migration preserves the original response, completed
tasks, approval, candidate, scope and all counters. It rejects workspace drift,
pending calls/effects and any existing effect for the failed operation. Ordinary
resume then makes a distinct compact-output request, counted against the existing
worker budget. Preparation itself does not call a model or apply changes. This
changes the transport contract, not the approved task boundaries or checks.

A blocking finding may use `evidence: []` to report an unverified concern or
missing evidence. It remains blocking and requires `passed=false`; an empty list
never proves a defect or authorizes passing. Informational findings still require
valid citations. Review packets now include a coordinator-recorded approval
receipt, a hash-verified copy of the approved pre-edit source, and before/after
file identities under `__review__/`. These references do not certify physical
checks. Missing or corrupted frozen preimages are rejected rather than recreated
from current implementations.

For an existing blocked review caused by omitted context, explicitly prepare
`--resume RUN --refresh-review-context MANIFEST --prepare-only`. The JSON contains
`previous_fingerprint`, `reason` and `reviews`, mapping both roles to exact
`{receipt, result_digest}`. This preserves current verification, original
responses, approval, completed work and all counters. On resume, passing roles
are revalidated and reused; failed roles reassess their original objections
against the added evidence in a new counted request. Any remaining blockers
still fail review. Preparation invokes no model, commands or implementation.

## Operator reporting, sizing and delivery

Tracked `simple` and `review` runs now separate implementation, automated
verification, desktop review, handoff preparation, integration and device
validation. Each stage in `report.json`'s `assurance_report.delivery` has an
owner and next action. A completed source workflow does **not** mean that its
changes have reached another project or passed device validation. The master
plan renders the same information.

Read any saved run without invoking a worker or changing its checkpoint:

```bash
devloop-max --assurance /absolute/path/to/run
```

Verification commands can declare their evidence boundary in the project's
`.copilot-pipeline.toml`. Existing configurations remain valid; undeclared
commands are reported as `unclassified`, never guessed from their names.

```toml
[verification]
commands = [["pio", "test", "-e", "native"], ["pio", "run", "-e", "esp32s3"]]
timeout_seconds = 900
baseline_policy = "require_clean"
manual_checks = ["Inspect the rendered layouts", "Confirm behavior on the physical device"]
unverified_boundaries = ["Production HTTP callbacks", "Hardware input and display drawing", "Concurrent device execution", "Progression completion-time distributions"]
evidence = [
  {argv=["pio", "test", "-e", "native"], kind="tested", scope=["Native game-state test cases"], limitations=["Does not execute ESP32 HTTP callbacks or display drawing"]},
  {argv=["pio", "run", "-e", "esp32s3"], kind="compiled", scope=["Configured firmware compilation and linking"], limitations=["No device execution"]},
]
manual_groups = [
  {kind="desktop", checks=["Inspect the rendered layouts"]},
  {kind="device", checks=["Confirm behavior on the physical device"]},
]
```

Kinds are `tested`, `compiled`, `simulated`, and `analyzed` (static analysis).
A Python companion renderer belongs to simulated evidence, not production
rendering coverage. A project-specific progression simulator can also declare
simulated evidence, with its seed, schedule assumptions and distribution metrics
in its output. Legal-path tests alone do not establish completion-time balance.
These declarations identify intended scope, not measured code coverage. Failed,
stale and accepted-baseline results do not support a passing coverage claim.

Before approval, tasks show path counts, existing source bytes, estimated changed
lines/return bytes and warnings. The planner prefers at most 12 paths and 48,000
serialized return bytes. Configure `max_task_paths` and
`max_task_response_bytes` under `[workflow]` to change these preferences. A task
exceeding the path or estimated return preference must be split into coherent,
check-passing increments or provide a size estimate and an `atomic_reason`.
Large existing artwork files can still use small compact edits/imports. Missing
estimates on small legacy-style tasks remain visible warnings. Estimates are
not measurements or a guarantee that a provider can return the proposal.

Approval prompts show both the Markdown delta and the task/verification contract
delta. Scope, acceptance checks, manual requirements, evidence dispositions and
substantive plan text are material. Approval is carried forward only for an
unchanged contract and equivalent line endings/trailing blank lines, on the
same candidate, with valid prior developer approval and no outstanding revision
feedback. Any other change goes back through approval.

Code reviewers own correctness and concrete failure scenarios. Acceptance
reviewers trace criteria to executable, compiled, simulated or deferred evidence.
Their prompts have distinct responsibilities; using the same configured model
still does not guarantee independent blind spots.

Manual checks retain every distinct requirement, remove only exact duplicates,
and use one desktop group followed by one device group. `Passed` confirms every
listed requirement in that group. Each group is checkpointed separately.
`Defer` is accepted only for device checks, is bound to the current candidate,
and leaves the run `awaiting_device`, not `completed`. Desktop requirements
cannot be deferred. Returning later reruns automated verification. Pending or
deferred device checks continue to block completion and PR publication.

After final automated verification, the pipeline prepares a handoff in the run's
`delivery/` directory, before asking for manual confirmation. Export explicitly:

```bash
devloop-max --export-handoff /absolute/path/to/run --output-dir /absolute/path/to/new-package
```

The package contains changed UTF-8 files and a manifest of source preimages,
postimages, checks and pending confirmations. It does not modify another project.
Unapproved extra source changes, drift and conflicting existing output are
rejected. Older verified runs may be inspected/exported when their original
snapshot is available. To explicitly migrate only a fully verified older run
into the new handoff/manual phase, preserving approval, evidence and budgets:

```bash
devloop-max --upgrade-handoff /absolute/path/to/run
devloop-max --resume /absolute/path/to/run
```

This migration refuses unfinished implementation, drift, uncertain workers or
pending file effects. It never resets budgets or fabricates old timings.

Integration is a separate, explicit operation on a named target:

```bash
devloop-max --integrate-handoff /absolute/path/to/run --target /absolute/path/to/main-project
```

It requires a current coordinator checkpoint, confirmed desktop requirements,
and confirmed or explicitly deferred device requirements. Every touched target
file must match its source preimage; unrelated target work remains intact.
Writes are journaled and replay-safe. The same required commands run in the
target, and target verification is recorded separately. Failure remains
`verification_failed`; successful source checks never substitute for it.
Integration does not commit, push or create a PR. Device confirmation made before
integration does not certify the target snapshot; target device checks need a
new confirmation bound to that integration. No target integration is implicit.

New worker receipts record phase, start time, measured duration and serialized
result bytes. Reports include spent calls, archived retries, cache hits, node
time, unknown historical timing and reviews with evidence-backed blockers.
Worker durations are summed work time, not parallel wall-clock makespan;
blocking-review counts are not counts of unique defects or proven fixes. No
token usage, historical duration or efficiency win is invented.

A shared firmware layout adapter and a realistic seeded progression simulator
remain project-specific improvements. This pipeline exposes those evidence gaps
rather than claiming that companion previews or legal paths already cover them.

## Performance and checkpoint storage

New saves use integrity-checked, compressed, content-addressed objects in
`checkpoint.sqlite3`. State/event rows and LangGraph checkpoints reference shared
objects instead of repeatedly embedding large receipts and source proposals.
Keep **both databases together** when copying a run: `graph.sqlite` now depends
on objects committed in `checkpoint.sqlite3`. Objects commit before a graph
checkpoint can refer to them. File intent journals and immediate worker receipts
retain their durability; uncertain operations never retry automatically.

Receipt-only saves skip report rendering. `report.json` and `master-plan.md`
refresh at graph node boundaries, approval/manual interrupts, and errors. They
are disposable views; SQLite remains authoritative. Older JSON checkpoints and
LangGraph serialization formats remain readable. Historical events are preserved;
existing large databases are not automatically compacted or deleted. The
coordinator fingerprint still prevents silently running new code against an old
approved checkpoint; format compatibility does not grant migration permission.

Frozen evidence catalogs and decoded contents are reused within a node. Source
and frozen-view hashes are still checked before reuse. Codex workers read their
frozen files directly, so their contexts no longer build unused inline source
excerpts. A changed source, artifact, or frozen view invalidates reuse.

Verification keeps mandatory commands and final review. Failed checks go to
diagnosis before requesting implementation reviews. Missing executables or
baseline timeouts block before model planning, with their diagnostics retained.
Reviewer cache keys ignore only `elapsed_seconds` on recognizable command
results. Criteria, command outputs, candidate, evidence, instructions, review
scope, and environment still matter. Exact request receipts retain their
original identities for recovery. Environment values are hashed, never exported.
There is no cross-run review cache; restore a changed worker environment or
explicitly reconcile its saved receipt before continuing.

Checks remain serial unless the project explicitly declares independent groups:

```toml
[verification]
commands = [["ruff", "check", "."], ["pytest"]]
parallel_groups = [[["ruff", "check", "."], ["pytest"]]]
```

Declare independence only after checking shared files, caches, ports, and build
outputs. In particular, do not group PlatformIO commands that share `.pio` state.
The existing concurrency limit applies, and result order stays deterministic.
Plan-added commands remain serial unless their exact argv is a configured member
of a declared group. Declarations are shown with the plan's verification contract.

Projects may declare reference-artifact producers in the same verification table:

```toml
artifact_producers = [
  {argv = ["python", "tools/render_preview.py", "--output", "{artifact_dir}/preview.png"], outputs = ["preview.png"], scope = ["Companion-renderer mock; production display and device behavior unverified"]}
]
```

Producer argv and expected outputs appear at approval. After automated checks
pass, the coordinator substitutes a private run output directory, executes argv
without a shell from the project root, and catalogs the outputs plus a provenance
receipt under `__artifacts__/`. Reviewers receive this evidence before dispatch.
Completed outputs are reused for the same candidate, producer, and environment
only after verifying their hashes. Missing outputs, changed evidence, or source
mutation block review; an interrupted producer remains uncertain and requires
explicit operator reconciliation. Source-changing commands are not appropriate
artifact producers. These files are references and never device confirmations.

After inspecting a failed/uncertain producer receipt and its actual effects,
authorize another attempt with `devloop-max --resume RUN --retry-artifact HASH`.
This explicitly permits repeating that command; ordinary resume never does.
Each attempt has a new output directory, the previous receipt remains recorded,
and implementation changes, approval and worker/repair counters are preserved.
At most three explicit producer retries are allowed per candidate/producer/
environment binding. Changed approved inputs require the usual replanning path.

The orchestration report includes automated node seconds (excluding waits
between human responses), check wall time, request sizes on worker receipts,
view reuse, snapshot hash time/bytes, checkpoint/export time and bytes, and
reviews avoided after failed checks. Local I/O counters cover the current
coordinator session through the preceding save/export; node and check totals
persist across resumes. Snapshot-byte counters cover coordinator snapshot calls,
not every internal read or physical disk transfer. Historical missing metrics
remain unknown. Summed worker/view durations are not parallel wall-clock time.

Run a reproducible storage-only comparison without workers or project commands:

```bash
.venv/bin/python -m tools.benchmark_storage --saves 25
.venv/bin/python -m tools.benchmark_storage --saves 25 --report /absolute/path/to/report.json
```

It reads the optional report, uses temporary databases, and verifies round-trip
state. It compares the prior full-state event layout against the new store;
it excludes exports, LangGraph, model latency, and verification commands. Use
matched live tasks and the new telemetry before claiming an end-to-end speedup.

## Proportional plans and conversation progress

Both workflows now instruct planners to deliver the smallest coherent change
that satisfies the request. Existing patterns are preferred; unrelated cleanup,
speculative infrastructure and optional improvements belong in follow-ups. Design
choices belong in the proposal; missing facts that prevent a responsible proposal
need clarification. Acceptance criteria, configured checks, bounded repairs and
developer approval remain the stopping and execution controls.

Devloop Max plans include `request_basis` on each task and a `design_changes`
array for necessary new dependencies or abstractions:

```json
{"kind":"dependency","description":"Use the required parser","reason":"Needed for the requested import format","paths":["pyproject.toml"]}
```

The deterministic pre-approval hook flags missing outcome linkage, duplicate
criteria/check declarations, and tasks with identical paths/criteria that may be
unnecessarily fragmented. These are advisories for developer judgment, not proof
that a task or abstraction is unnecessary. Malformed design declarations or paths
outside the plan are rejected. No extra reviewer or judge call is introduced.
New dependency declarations in `pyproject.toml`, `package.json`, and
`requirements*.txt`/`requirements*.in` are fenced against the justified approved
design changes before Devloop Max applies any proposal. Other dependency formats
and semantic scope still rely on approved paths and independent review.

Task IDs persist through revisions. Newly discovered work appears as proposed
until approval. Renumbering identical work or assigning retired IDs to different
work is rejected. Removed work is retained with its evidence in the revision
history/retired list; unchanged completed items retain their attempts and evidence.
Changed acceptance, paths, checks, or dependency/abstraction declarations require
the ordinary revised-plan approval. Routine implementation choices within the
approved contract do not introduce a new approval gate. Reviewers keep optional
improvements separate from genuine acceptance blockers.

### View progress directly in the conversation

The controller prints a Markdown progress card at meaningful milestones and gates.
Both maintained and installed skills instruct Codex to relay that card directly
in chat, rather than only linking a file. You can ask “show progress”, “what
changed?”, or “where did we pause?” At approval/manual gates, those phrases are
read-only commands: they display the card and keep the same gate pending, with no
revision feedback, approval, or model call. They do not resume a paused run.

Inspect a tracked run independently of an active controller:

```bash
devloop-max --progress RUN_ID_OR_DIRECTORY
devloop-max --progress RUN_ID_OR_DIRECTORY --progress-format json
devloop-max --progress RUN_ID_OR_DIRECTORY --progress-format mermaid
```

These commands read authoritative SQLite state in read-only mode. They do not
inspect the project, authenticate a backend, run models/checks, or migrate an old
checkpoint. A stale exported report therefore does not hide a newer durable
receipt. The Mermaid output is a top-to-bottom phase overview; the card contains
the evolving task list, dependencies, proposed work and retired IDs.

The card shows the approved denominator separately from proposed/revised tasks,
explicit task-list changes, current/blocked items, stale verification, accepted
baseline failures, outstanding manual requirements, device deferral and recorded
integration status. Task counts are not a time estimate or completion percentage.
Passed builds and simulated previews never become device confirmations. Milestone
cards prioritize active/blocked/proposed rows and remain bounded; `--progress`
shows every task. `progress.md` and `progress.json` are disposable projections
exported beside `master-plan.md` and `report.json` at node boundaries.

For the linear workflow:

```bash
devloop --progress /absolute/path/to/report.json
devloop --progress /absolute/path/to/report.json --progress-format json
```

Linear cards show phases, checks and repairs, with no invented task count or
durable resume. The report's `.progress.md` sidecar is updated as execution
streams. New linear planner prompts request a separate structured `scope` block:

````text
```scope
{"allowed_paths":["feature.py","tests/test_feature.py"],"acceptance_criteria":["Requested behavior"],"design_changes":[]}
```
````

Legacy plans without this block remain usable with an explicit scope advisory.
With a scoped plan, file-tool writes are checked before mutation. Codex direct
writes and shell commands are audited after execution (including provider errors);
out-of-scope paths or undeclared supported dependency changes halt without an
automatic repair or rollback. Changes remain for developer inspection. This is
a scope check, not process isolation or a guarantee about effects outside the
workspace. Use Devloop Max's coordinator-owned writes for stronger enforcement.

Conversation updates occur while a run is being followed. Idle chats receive no
push updates unless a separate notification mechanism is explicitly configured.
The progress interface is observational: editing its exported files cannot approve
plans, complete tasks, reset budgets or waive verification. Existing coordinator
fingerprint/migration requirements still apply to execution of older runs.
