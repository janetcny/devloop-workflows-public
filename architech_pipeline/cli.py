"""Local terminal controller for durable, tracked development runs."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import uuid
from pathlib import Path

from .config import WorkflowConfig, load_workflow
from .evidence import capture_snapshot
from .graph import Coordinator, coordinator_fingerprint
from .persistence import RunStore, workspace_lease
from .progress import ask_with_progress, format_progress

logger = logging.getLogger(__name__)


def runs_home() -> Path:
    return Path.home() / ".local" / "state" / "devloop" / "runs"


def resolve_run(value: str) -> Path:
    direct = Path(value).expanduser()
    path = direct.resolve() if direct.is_dir() else runs_home() / value
    if not (path / "checkpoint.sqlite3").is_file():
        raise FileNotFoundError(f"No saved Devloop run at {path}")
    return path


def main(argv=None, *, runtime=None, runner=None, input_fn=None) -> int:
    parser = argparse.ArgumentParser(
        description="Durable Devloop task tracker and multi-agent workflow"
    )
    parser.add_argument("task", nargs="?")
    parser.add_argument("--profile", choices=("simple", "review", "compat"))
    parser.add_argument("--backend", choices=("codex", "openai"))
    parser.add_argument("--resume", help="Saved run ID or run directory")
    parser.add_argument(
        "--extend-repair-budget",
        type=Path,
        help="With --resume, apply an audited repair-budget extension JSON; spent attempts and approval are preserved",
    )
    parser.add_argument(
        "--synthesize-plan",
        action="store_true",
        help="With --resume, reuse complete saved reviews for the reserved synthesis call; no fresh discussion or budget reset",
    )
    parser.add_argument(
        "--import-plan-proposal",
        type=Path,
        help="Import an audited unapproved proposal from a completed saved synthesis receipt; no new model call",
    )
    parser.add_argument(
        "--refresh-planning",
        action="store_true",
        help="With --resume, explicitly revalidate an untouched initial planning checkpoint after a coordinator fix; preserves budgets",
    )
    parser.add_argument(
        "--run-dir", type=Path, help="New run directory outside the target project"
    )
    parser.add_argument("--status", help="Show a saved run without invoking a model")
    parser.add_argument(
        "--progress",
        help="Show an inline progress card from saved state, with no model calls",
    )
    parser.add_argument(
        "--progress-format", choices=("markdown", "json", "mermaid"), default="markdown"
    )
    parser.add_argument("--list-runs", action="store_true")
    parser.add_argument("--pause-after-item", action="store_true")
    parser.add_argument(
        "--planning-review-mode",
        choices=("full", "lean"),
        help="Explicit review-mode change on an initial planning refresh",
    )
    parser.add_argument(
        "--evidence-manifest",
        type=Path,
        help="JSON manifest of explicit external reference files to freeze and catalog",
    )
    parser.add_argument(
        "--extend-planning-calls",
        type=int,
        default=0,
        help="Explicit additional planning calls during an untouched planning refresh; counters are preserved",
    )
    parser.add_argument(
        "--extension-reason",
        default="",
        help="Required explanation for a planning budget extension",
    )
    parser.add_argument(
        "--prepare-only",
        action="store_true",
        help="Prepare a refreshed checkpoint and release locks without invoking any model",
    )
    parser.add_argument(
        "--allow-control-file",
        action="append",
        default=[],
        help="Explicit exact project configuration file permitted for this run; repeat as needed",
    )
    parser.add_argument(
        "--retry-worker",
        help="Explicitly retry an uncertain read-only worker hash on resume; budgets remain consumed",
    )
    parser.add_argument(
        "--retry-artifact",
        help="With --resume, explicitly repeat a failed/uncertain producer after inspecting its effects; preserves implementation budgets",
    )
    parser.add_argument(
        "--recover-reviews",
        type=Path,
        help="Explicit audited migration of legacy cached reviews at an approved blocked verification checkpoint",
    )
    parser.add_argument(
        "--recover-implementation",
        type=Path,
        help="Explicit migration of an approved empty implementation response to compact edits",
    )
    parser.add_argument(
        "--refresh-review-context",
        type=Path,
        help="Prepare missing approval/pre-edit review evidence; retain blockers and passing results",
    )
    parser.add_argument("--create-pr", action="store_true")
    parser.add_argument("--branch")
    parser.add_argument(
        "--report", type=Path, help="Optional additional JSON report export"
    )
    parser.add_argument(
        "--assurance",
        help="Show evidence boundaries, delivery stages and orchestration costs without invoking workers",
    )
    parser.add_argument(
        "--export-handoff",
        help="Export the verified changed files of a saved run without integrating them",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="Dedicated handoff output directory, with --export-handoff",
    )
    parser.add_argument(
        "--integrate-handoff",
        help="Explicitly integrate a verified saved run into --target and verify there",
    )
    parser.add_argument(
        "--target", type=Path, help="Separate project root for explicit integration"
    )
    parser.add_argument(
        "--upgrade-handoff",
        help="Explicitly upgrade only a fully verified saved run into the handoff/manual phase; no worker calls",
    )
    args = parser.parse_args(argv)
    if args.progress:
        if any(
            value
            for name, value in vars(args).items()
            if name not in {"progress", "progress_format"}
        ):
            parser.error(
                "--progress is a read-only action; do not combine it with start/resume options"
            )
        try:
            print(
                format_progress(
                    RunStore.readonly(resolve_run(args.progress)), args.progress_format
                )
            )
            return 0
        except (ValueError, OSError, sqlite3.Error) as exc:
            print(f"Progress unavailable: {exc}")
            return 1
    if args.progress_format != "markdown":
        parser.error("--progress-format requires --progress")
    if args.extend_repair_budget and (
        not args.resume
        or any(
            value
            for name, value in vars(args).items()
            if name
            not in {"resume", "extend_repair_budget", "prepare_only", "progress_format"}
        )
    ):
        parser.error(
            "--extend-repair-budget requires only --resume and optional --prepare-only"
        )
    if args.retry_artifact and (
        not args.resume
        or args.retry_worker
        or args.refresh_planning
        or args.recover_reviews
        or args.recover_implementation
        or args.refresh_review_context
        or args.synthesize_plan
        or args.import_plan_proposal
        or args.evidence_manifest
        or args.prepare_only
        or args.status
        or args.list_runs
        or args.assurance
        or args.export_handoff
        or args.integrate_handoff
        or args.upgrade_handoff
    ):
        parser.error(
            "--retry-artifact requires an ordinary resume with unchanged approved inputs"
        )
    actions = [
        args.assurance,
        args.export_handoff,
        args.integrate_handoff,
        args.upgrade_handoff,
    ]
    if sum(bool(a) for a in actions) > 1 or (
        any(actions)
        and (
            args.resume
            or args.task
            or args.backend
            or args.profile
            or args.create_pr
            or args.status
            or args.list_runs
        )
    ):
        parser.error(
            "Choose one reporting/delivery action without a run-start or resume action"
        )
    if (
        (args.output_dir and not args.export_handoff)
        or (args.target and not args.integrate_handoff)
        or (args.integrate_handoff and not args.target)
    ):
        parser.error(
            "--output-dir requires --export-handoff; integration requires --target"
        )
    if args.refresh_review_context and (
        not args.resume
        or args.recover_implementation
        or args.recover_reviews
        or args.refresh_planning
        or args.synthesize_plan
        or args.import_plan_proposal
        or args.retry_worker
        or args.evidence_manifest
        or args.extend_planning_calls
        or args.planning_review_mode
        or args.extension_reason
    ):
        parser.error(
            "--refresh-review-context requires --resume with unchanged approval and verification"
        )
    if args.recover_implementation and (
        not args.resume
        or args.recover_reviews
        or args.refresh_planning
        or args.synthesize_plan
        or args.import_plan_proposal
        or args.retry_worker
        or args.evidence_manifest
        or args.extend_planning_calls
        or args.planning_review_mode
        or args.extension_reason
    ):
        parser.error(
            "--recover-implementation requires --resume with unchanged approved scope and budgets"
        )
    if args.recover_reviews and (
        not args.resume
        or args.refresh_planning
        or args.synthesize_plan
        or args.import_plan_proposal
        or args.retry_worker
        or args.evidence_manifest
        or args.extend_planning_calls
        or args.planning_review_mode
        or args.extension_reason
    ):
        parser.error(
            "--recover-reviews requires --resume with unchanged approved inputs and budgets"
        )
    if args.refresh_planning and (not args.resume or args.retry_worker):
        parser.error(
            "--refresh-planning requires --resume and cannot combine with --retry-worker"
        )
    if (
        args.extend_planning_calls or args.extension_reason or args.planning_review_mode
    ) and not args.refresh_planning:
        parser.error(
            "Budget extensions and --prepare-only require --resume with --refresh-planning"
        )
    if args.import_plan_proposal and (
        not args.resume
        or args.refresh_planning
        or args.synthesize_plan
        or args.retry_worker
        or args.evidence_manifest
        or args.extend_planning_calls
        or args.planning_review_mode
    ):
        parser.error(
            "--import-plan-proposal requires --resume with unchanged planning inputs"
        )
    if args.prepare_only and not (
        args.refresh_planning
        or args.synthesize_plan
        or args.import_plan_proposal
        or args.recover_reviews
        or args.recover_implementation
        or args.refresh_review_context
        or args.extend_repair_budget
    ):
        parser.error("--prepare-only requires a planning refresh or direct synthesis")
    if args.synthesize_plan and (
        not args.resume
        or args.refresh_planning
        or args.retry_worker
        or args.evidence_manifest
        or args.extend_planning_calls
        or args.planning_review_mode
    ):
        parser.error(
            "--synthesize-plan requires --resume and unchanged saved reviews/evidence/settings"
        )
    if args.resume and args.evidence_manifest and not args.refresh_planning:
        parser.error("Changing external evidence on resume requires --refresh-planning")
    ask = input_fn or input
    coordinator = None
    store = None
    try:
        if any(actions):
            from .delivery import export_handoff, integrate
            from .reporting import build_report

            selected = (
                args.assurance
                or args.export_handoff
                or args.integrate_handoff
                or args.upgrade_handoff
            )
            store = RunStore(resolve_run(selected))
            with store.lease():
                saved = store.load()
                root = Path(saved["root"])
                if args.assurance:
                    print(json.dumps(build_report(saved), indent=2))
                    return 0
                if args.upgrade_handoff:
                    coordinator = Coordinator(
                        root,
                        store,
                        config=WorkflowConfig(**saved["workflow"]),
                        backend=saved["backend"],
                        runtime=runtime,
                        runner=runner,
                    )
                    with workspace_lease(root):
                        coordinator.prepare_handoff_upgrade()
                    print(
                        f"Verified handoff migration prepared without model calls. Resume: {saved['resume_command']}"
                    )
                    return 2
                if (
                    args.integrate_handoff
                    and saved.get("coordinator_fingerprint")
                    != coordinator_fingerprint()
                ):
                    raise ValueError(
                        "Explicit integration requires a current coordinator checkpoint; read-only assurance/export remain available for older runs"
                    )
                with workspace_lease(root):
                    if args.export_handoff:
                        saved["delivery"] = export_handoff(
                            root, saved, store, args.output_dir
                        )
                    else:
                        from .legacy import run_process

                        saved["delivery"] = integrate(
                            root, args.target, saved, store, runner or run_process
                        )
                    store.save(saved)
                    print(json.dumps(saved["delivery"], indent=2))
                    return (
                        0
                        if args.export_handoff
                        or saved["delivery"]["integration"]["status"] == "verified"
                        else 1
                    )
        if args.list_runs:
            for path in sorted(runs_home().glob("*/report.json")):
                state = json.loads(path.read_text())
                complete = sum(item["status"] == "completed" for item in state["tasks"])
                print(
                    f"{state['run_id']}  {state['pipeline_status']}  {complete}/{len(state['tasks'])}  {state['task'].splitlines()[0]}"
                )
            return 0
        if args.status:
            print((resolve_run(args.status) / "master-plan.md").read_text())
            return 0
        if args.resume:
            store = RunStore(resolve_run(args.resume))
            saved = store.load()
            root = Path(saved["root"])
            config = WorkflowConfig(**saved["workflow"])
            backend = saved["backend"]
            if (
                args.profile
                or args.backend
                or args.task
                or args.create_pr
                or args.branch
                or args.allow_control_file
            ):
                raise ValueError(
                    "Resume uses frozen task, profile, backend, and publication settings"
                )
        else:
            if args.create_pr != bool(args.branch):
                raise ValueError("Use --create-pr and --branch together")
            root = Path.cwd().resolve()
            config = load_workflow(root, args.profile)
            if config.profile == "compat":
                from .legacy import main as legacy_main

                arguments = list(sys.argv[1:] if argv is None else argv)
                if args.profile is None:
                    arguments += ["--profile", "compat"]
                return legacy_main(arguments)
            backend = args.backend or "codex"
            store = RunStore(
                args.run_dir.expanduser().resolve()
                if args.run_dir
                else runs_home() / str(uuid.uuid4())
            )
            if (store.directory / "report.json").exists():
                raise ValueError("Run directory already contains a run; use --resume")
        # Injected runtimes are for deterministic tests. Real backends verify
        # their own authentication without reading/copying credential files.
        if runtime is None and not args.prepare_only:
            if backend == "codex":
                from .legacy import CodexBackend

                CodexBackend().check_auth(root)
            elif not os.environ.get("OPENAI_API_KEY"):
                raise RuntimeError("OpenAI backend requires OPENAI_API_KEY")
        coordinator = Coordinator(
            root, store, config=config, backend=backend, runtime=runtime, runner=runner
        )
        with workspace_lease(root), store.lease():
            if args.resume:
                state = store.load()
                if args.extend_repair_budget:
                    coordinator.extend_repair_budget(args.extend_repair_budget)
                    state = store.load()
                    if args.prepare_only:
                        print(
                            f"Repair limit: {state['workflow']['max_repairs']} "
                            f"({state['repair_count']} spent); diagnosis limit: "
                            f"{state['workflow']['diagnosis_call_limit']} "
                            f"({state['diagnosis_calls']} spent). "
                            f"Resume: {state['resume_command']}"
                        )
                        return 2
                if args.refresh_review_context:
                    coordinator.prepare_review_context_refresh(
                        args.refresh_review_context
                    )
                    state = store.load()
                    if args.prepare_only:
                        print(
                            f"Prepared review context without model calls or repairs. Resume: {state['resume_command']}"
                        )
                        return 2
                if args.recover_implementation:
                    coordinator.prepare_implementation_recovery(
                        args.recover_implementation
                    )
                    state = store.load()
                    if args.prepare_only:
                        print(
                            f"Prepared compact implementation output without model calls. Resume: {state['resume_command']}"
                        )
                        return 2
                if args.recover_reviews:
                    coordinator.prepare_review_recovery(args.recover_reviews)
                    state = store.load()
                    if args.prepare_only:
                        print(
                            f"Prepared review recovery; approval and applied changes preserved. Resume: {state['resume_command']}"
                        )
                        return 2
                if args.import_plan_proposal:
                    coordinator.prepare_plan_proposal(args.import_plan_proposal)
                    state = store.load()
                    if args.prepare_only:
                        print(
                            "Prepared unapproved operator proposal without model calls"
                        )
                        return 2
                if args.synthesize_plan:
                    coordinator.prepare_synthesis()
                    state = store.load()
                    if args.prepare_only:
                        state.update(
                            pipeline_status="paused",
                            pause_reason="Complete saved reviews handed to synthesis; awaiting resume",
                        )
                        store.save(state)
                        print(
                            f"Prepared direct synthesis without model calls. Resume: {state['resume_command']}"
                        )
                        return 2
                if args.refresh_planning:
                    coordinator.refresh_planning(
                        evidence_manifest=args.evidence_manifest,
                        extra_planning_calls=args.extend_planning_calls,
                        extension_reason=args.extension_reason,
                        planning_review_mode=args.planning_review_mode,
                    )
                    state = store.load()
                    if args.prepare_only:
                        state.update(
                            pipeline_status="paused",
                            pause_reason="External evidence and planning allowance prepared; awaiting resume",
                        )
                        store.save(state)
                        print(
                            f"Prepared {state['run_id']}; no model calls. Resume: {state['resume_command']}"
                        )
                        print(
                            f"Planning allowance: {state['workflow']['planning_call_limit']}; prior discussion calls: {state['discussion_checkpoint'].get('calls', 0)}"
                        )
                        return 2
                if args.retry_worker:
                    key = args.retry_worker
                    job = state["worker_jobs"].get(key)
                    if not job or job["status"] == "completed":
                        raise ValueError(
                            "--retry-worker must name an uncertain worker receipt"
                        )
                    state["history"].append(
                        {"explicit_worker_retry": key, "previous": job}
                    )
                    del state["worker_jobs"][key]
                    state.get("planning_call_reservations", {}).pop(key, None)
                    state["discussion_checkpoint"].get("jobs", {}).pop(key, None)
                    store.save(state)
                if args.retry_artifact:
                    from .artifacts import authorize_retry

                    state = authorize_retry(coordinator, args.retry_artifact)
                print(f"Resuming {state['run_id']} at {root}")
                result = coordinator.invoke()
            else:
                task = args.task if args.task is not None else ask("Feature request: ")
                publication = None
                if args.create_pr:
                    from .legacy import checked

                    if (
                        Path(
                            checked(["git", "rev-parse", "--show-toplevel"], root)
                        ).resolve()
                        != root
                    ):
                        raise RuntimeError("PR mode must run at the Git root")
                    if checked(
                        ["git", "status", "--porcelain", "--untracked-files=all"], root
                    ):
                        raise RuntimeError(
                            "PR mode requires an initially clean working tree"
                        )
                    checked(["gh", "auth", "status"], root)
                    publication = {
                        "branch": args.branch,
                        "initial_head": checked(["git", "rev-parse", "HEAD"], root),
                        "initial_branch": checked(
                            ["git", "branch", "--show-current"], root
                        ),
                        "initial_snapshot": capture_snapshot(root),
                    }
                state = coordinator.create(
                    task,
                    pause_after_item=args.pause_after_item,
                    publication=publication,
                    control_paths=args.allow_control_file,
                    evidence_manifest=args.evidence_manifest,
                )
                print(
                    f"Run: {state['run_id']}\nMaster plan: {store.directory / 'master-plan.md'}\nResume: {state['resume_command']}"
                )
                result = coordinator.invoke(state)
            while result.get("__interrupt__"):
                payload = result["__interrupt__"][0].value
                state = result["run"]
                state["pending"] = payload
                state["pipeline_status"] = (
                    "awaiting_manual" if payload["kind"] == "manual" else "paused"
                )
                store.save(state)
                print("\n" + json.dumps(payload, indent=2))
                answer = ask_with_progress(ask, "\n> ", state).strip()
                if answer in {"Pause", "Pending", ""}:
                    print(f"Paused. Resume with: {state['resume_command']}")
                    return 2
                result = coordinator.invoke(response=answer)
            state = result["run"]
            if args.report:
                args.report.expanduser().write_text(
                    json.dumps(state, indent=2), encoding="utf-8"
                )
            complete = sum(item["status"] == "completed" for item in state["tasks"])
            print(
                f"{state['pipeline_status']}: {complete}/{len(state['tasks'])} work items. Master plan: {store.directory / 'master-plan.md'}"
            )
            if state.get("pr_url"):
                print(state["pr_url"])
            return (
                0
                if state["pipeline_status"] == "completed"
                else 2
                if state["pipeline_status"] == "awaiting_device"
                else 1
            )
    except (KeyboardInterrupt, EOFError):
        if store is not None:
            try:
                state = store.load()
                state.update(
                    pipeline_status="paused", pause_reason="Developer cancellation"
                )
                store.save(state)
            except FileNotFoundError:
                pass
        print(
            "Paused by developer; saved model-call intents and file effects will be reconciled on resume."
        )
        return 130
    except Exception as exc:
        if any(actions):
            print(f"Reporting/delivery action blocked: {type(exc).__name__}: {exc}")
            return 1
        logger.exception("Devloop workflow blocked")
        if store is not None:
            try:
                state = store.load()
                state.update(
                    pipeline_status="blocked", error_log=f"{type(exc).__name__}: {exc}"
                )
                store.save(state)
            except FileNotFoundError:
                pass
        print(f"Blocked: {type(exc).__name__}: {exc}")
        return 1
    finally:
        if coordinator is not None:
            coordinator.close()
