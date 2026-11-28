import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError

from .adapter import approve_project_checks, propose_project_checks
from .author import restart_test_author
from .baseline import approve_exception, run_baseline
from .gate import evaluate_gate
from .gate2 import approve_gate_review
from .job import (
    ConfigurationError,
    FactoryError,
    GateAttemptsExhausted,
    attach_worktree,
    create_job,
    initialize_job,
    list_jobs,
    register_spec,
    register_slice_plan,
    register_tests,
    read_job,
    release_worktree,
    repair_worktree,
    resume_job,
    run_job,
    transition_job,
    inspect_job_journal,
)


def _parser():
    parser = argparse.ArgumentParser(prog="factory")
    commands = parser.add_subparsers(dest="command", required=True)
    project = commands.add_parser("project")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    checks = project_commands.add_parser("checks")
    checks_commands = checks.add_subparsers(dest="checks_command", required=True)
    propose = checks_commands.add_parser("propose")
    propose.add_argument("--project", required=True, type=Path)
    approve = checks_commands.add_parser("approve")
    approve.add_argument("--project", required=True, type=Path)
    approve.add_argument("--proposal", required=True, type=Path)
    approve.add_argument("--approve", action="store_true")
    job = commands.add_parser("job")
    job_commands = job.add_subparsers(dest="job_command", required=True)
    new = job_commands.add_parser("new")
    new.add_argument("--project", required=True, type=Path)
    new.add_argument("--title", required=True)
    prepare = job_commands.add_parser("prepare")
    prepare.add_argument("job_id")
    prepare.add_argument("--stage", choices=("spec", "tests", "plan"), required=True)
    prepare.add_argument("--path", required=True, type=Path)
    prepare.add_argument("--init-script", type=Path)
    prepare.add_argument("--scope", type=Path)
    prepare.add_argument("--approve", action="store_true")
    initialize = job_commands.add_parser("initialize")
    initialize.add_argument("job_id")
    initialize.add_argument("--profile", required=True)
    run = job_commands.add_parser("run")
    run.add_argument("job_id")
    run.add_argument("--profile", required=True)
    status = job_commands.add_parser("status")
    status.add_argument("job_id")
    transition = job_commands.add_parser("transition")
    transition.add_argument("job_id")
    transition.add_argument("target", choices=("NEEDS_HUMAN", "FAILED"))
    transition.add_argument("--reason", required=True)
    resume = job_commands.add_parser("resume")
    resume.add_argument("job_id")
    resume.add_argument("--reason", required=True)
    gate = job_commands.add_parser("gate")
    gate.add_argument("job_id")
    gate.add_argument("--base", required=True)
    gate.add_argument("--mode", choices=("fast", "full"), required=True)
    gate.add_argument("--slice")
    journal = job_commands.add_parser("journal")
    journal_commands = journal.add_subparsers(dest="journal_command", required=True)
    journal_inspect = journal_commands.add_parser("inspect")
    journal_inspect.add_argument("job_id")
    review = job_commands.add_parser("gate-review")
    review_commands = review.add_subparsers(dest="review_command", required=True)
    review_approve = review_commands.add_parser("approve")
    review_approve.add_argument("job_id")
    review_approve.add_argument("--stage", choices=("slice", "final"), required=True)
    review_approve.add_argument("--slice")
    review_approve.add_argument("--reason", required=True)
    review_approve.add_argument("--approve", action="store_true")
    worktree = job_commands.add_parser("worktree")
    worktree_commands = worktree.add_subparsers(
        dest="worktree_command", required=True
    )
    attach = worktree_commands.add_parser("attach")
    attach.add_argument("job_id")
    attach.add_argument("--branch", required=True)
    repair = worktree_commands.add_parser("repair")
    repair.add_argument("job_id")
    release = worktree_commands.add_parser("release")
    release.add_argument("job_id")
    job_commands.add_parser("list")
    baseline = job_commands.add_parser("baseline")
    baseline_commands = baseline.add_subparsers(dest="baseline_command", required=True)
    baseline_run = baseline_commands.add_parser("run")
    baseline_run.add_argument("job_id")
    baseline_exception = baseline_commands.add_parser("approve-exception")
    baseline_exception.add_argument("job_id")
    baseline_exception.add_argument("--attempt", required=True)
    baseline_exception.add_argument("--test", required=True)
    baseline_exception.add_argument("--reason", required=True)
    baseline_exception.add_argument("--approve", action="store_true")
    author = job_commands.add_parser("test-author")
    author_commands = author.add_subparsers(dest="author_command", required=True)
    author_restart = author_commands.add_parser("restart")
    author_restart.add_argument("job_id")
    author_restart.add_argument("--discard-manifest", required=True, type=Path)
    author_restart.add_argument("--approve", action="store_true")
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if args.command == "project":
            if args.checks_command == "propose":
                result = propose_project_checks(Path.cwd(), args.project)
            else:
                result = approve_project_checks(
                    Path.cwd(), args.project, args.proposal, args.approve
                )
        elif args.job_command == "new":
            result = create_job(Path.cwd(), args.project, args.title)
        elif args.job_command == "prepare":
            if args.stage == "spec":
                result = register_spec(
                    Path.cwd(), args.job_id, args.path, args.approve, args.scope
                )
            elif args.stage == "tests":
                result = register_tests(
                    Path.cwd(), args.job_id, args.path, args.approve
                )
            else:
                result = register_slice_plan(
                    Path.cwd(),
                    args.job_id,
                    args.path,
                    args.init_script,
                    args.approve,
                )
        elif args.job_command == "initialize":
            result = initialize_job(Path.cwd(), args.job_id, args.profile)
        elif args.job_command == "run":
            result = run_job(Path.cwd(), args.job_id, args.profile)
        elif args.job_command == "status":
            result = read_job(Path.cwd(), args.job_id)
        elif args.job_command == "transition":
            result = transition_job(Path.cwd(), args.job_id, args.target, args.reason)
        elif args.job_command == "resume":
            result = resume_job(Path.cwd(), args.job_id, args.reason)
        elif args.job_command == "gate":
            result = evaluate_gate(
                Path.cwd(), args.job_id, args.base, args.mode, args.slice
            )
            output = {
                "verdict": result.verdict,
                "report_path": str(result.report_path),
                "report": result.report,
            }
            print(json.dumps(output, sort_keys=True))
            return 0 if result.verdict in {"PASS", "PASS_WITH_EXCEPTION"} else 1
        elif args.job_command == "journal":
            result = inspect_job_journal(Path.cwd(), args.job_id)
        elif args.job_command == "gate-review":
            result = approve_gate_review(
                Path.cwd(), args.job_id, args.stage, args.slice, args.reason, args.approve
            )
        elif args.job_command == "baseline":
            if args.baseline_command == "run":
                result = run_baseline(Path.cwd(), args.job_id)
            else:
                result = approve_exception(
                    Path.cwd(),
                    args.job_id,
                    args.attempt,
                    args.test,
                    args.reason,
                    args.approve,
                )
        elif args.job_command == "test-author":
            result = {
                "test_author": restart_test_author(
                    Path.cwd(), args.job_id, args.discard_manifest, args.approve
                )
            }
        elif args.job_command == "worktree":
            if args.worktree_command == "attach":
                result = attach_worktree(Path.cwd(), args.job_id, args.branch)
            elif args.worktree_command == "repair":
                result = repair_worktree(Path.cwd(), args.job_id)
            else:
                result = release_worktree(Path.cwd(), args.job_id)
        else:
            result = list_jobs(Path.cwd())
    except GateAttemptsExhausted as error:
        print(str(error), file=sys.stderr)
        return 3
    except (ConfigurationError, ValidationError) as error:
        print(str(error), file=sys.stderr)
        return 2
    except FactoryError as error:
        print(str(error), file=sys.stderr)
        return 1
    except OSError as error:
        print(str(error), file=sys.stderr)
        return 1

    print(json.dumps(result, sort_keys=True))
    baseline = result.get("baseline") if isinstance(result, dict) else None
    if baseline and baseline["status"] == "COMPLETED" and baseline["verdict"] != "PASS":
        return 1
    author_run = result.get("test_author") if isinstance(result, dict) else None
    if author_run and author_run["outcome"] != "OK":
        return 1
    red_run = result.get("red") if isinstance(result, dict) else None
    if red_run and red_run["outcome"] != "RED":
        return 1
    return 0
