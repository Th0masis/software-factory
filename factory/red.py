import getpass
import json
import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from .adapter import (
    SHA256,
    _canonical,
    _read_regular,
    _sha256,
    _write_new,
    load_approved_adapter,
    run_approved_adapter,
)
from .author import TASK, _candidate_diff, _check_candidate, _git, _head, approve_g1
from .baseline import (
    ADAPTER_REPORT_KEYS,
    COMMIT_SHA,
    EVENT_KEYS,
    REQUEST_KEYS,
    _check_checks_and_tests,
    _expect,
    _request_hash,
    _timestamp,
    _unique_ids,
    _uuid,
    capture_environment,
)
from .g0 import _g0_status, _last_baseline, _read_input, parse_scope
from .gate import _validate_secret_env_vars
from .job import (
    ConfigurationError,
    FactoryConfig,
    FactoryError,
    JobRecord,
    _job_location,
    _job_lock,
    _load_model,
    _persist_event,
    _read_event_log,
    _read_job_contents,
    _reject_json_constant,
    _strict_json_object,
    _validate_job_project,
    _validate_registered_worktree,
    _worktree_entries,
    _worktree_path,
)

RED_FIELDS = {
    "attempt_id",
    "started_seq",
    "g1_seq",
    "base_sha",
    "request_path",
    "request_sha256",
    "environment_sha256",
    "report_path",
    "report_sha256",
    "outcome",
}
RED_STARTED_FIELDS = {
    "attempt_id",
    "g1_seq",
    "base_sha",
    "request_path",
    "request_sha256",
    "manifest_sha256",
    "environment_path",
    "environment_sha256",
}
STARTED_FIELDS = {
    "checkpoint_id",
    "g1_seq",
    "red_attempt_id",
    "red_report_sha256",
    "parent_sha",
    "paths",
}
COMPLETED_FIELDS = {
    "checkpoint_id",
    "intent_seq",
    "checkpoint_sha",
    "gate_base_sha",
    "parent_sha",
    "paths",
}
REPORT_KEYS = {
    "schema_version",
    "gate_type",
    "job_id",
    "attempt_id",
    "g1_seq",
    "job_base_sha",
    "head_sha",
    "manifest_sha256",
    "candidate_paths",
    "started_at",
    "completed_at",
    "duration_ms",
    "inputs",
    "checks",
    "tests",
    "diagnostics",
    "logs",
    "log_sha256",
    "adapter",
    "outcome",
}
EVENT_TYPES = {
    "RED_STARTED",
    "RED_COMPLETED",
    "CHECKPOINT_STARTED",
    "CHECKPOINT_COMPLETED",
}


def _append_event(job_dir, current, updated, kind, reason, details):
    event = {
        "seq": current["last_event"]["seq"] + 1,
        "ts": updated.updated_at,
        "job_id": updated.job_id,
        "type": kind,
        "actor": getpass.getuser(),
        "reason": reason,
        "data": updated.model_dump(mode="json"),
        **details,
    }
    return _persist_event(job_dir, event, updated)


def _commit(worktree, message):
    _git(
        worktree,
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-verify",
        "--quiet",
        "-m",
        message,
    )


def _manifest_ids(manifest):
    return sorted(test["id"] for test in json.loads(manifest)["tests"])


def _latest_g1(events):
    approvals = [item for item in events if item["type"] == "G1_APPROVED"]
    if not approvals:
        raise FactoryError("there is no approved G1 candidate")
    return approvals[-1]


def _reject_job_paths(job_dir, *parts):
    path = job_dir
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ConfigurationError(f"invalid red artifact path: {path}")
    return path


def _worktree(factory_root, job):
    if job.worktree_status != "attached" or not job.work_branch or not job.worktree_path:
        raise FactoryError("red requires an attached worktree")
    project_root, _ = _validate_job_project(job)
    worktree = _worktree_path(factory_root, job)
    if Path(job.worktree_path).resolve() != worktree.resolve() or worktree.is_symlink():
        raise ConfigurationError("registered worktree path has changed")
    _validate_registered_worktree(
        project_root, worktree, job.work_branch, _worktree_entries(project_root)
    )
    return project_root, worktree


def _check_worktree_candidate(worktree, job_dir, g0, g1):
    scope = parse_scope(_read_regular(job_dir / g0["scope_path"], ConfigurationError))
    if os.path.lexists(worktree / TASK):
        raise FactoryError("the Test Author task file is still present")
    hashes = _check_candidate(worktree, g1["job_base_sha"], scope)
    if hashes != {item["path"]: item["sha256"] for item in g1["candidate_paths"]}:
        raise FactoryError("the worktree no longer matches the approved candidate")
    if _sha256(_candidate_diff(worktree, hashes)) != g1["diff_sha256"]:
        raise FactoryError("the worktree diff no longer matches the approved candidate")
    return hashes


def _preflight(factory_root, job_dir, job, events, g0, g1):
    project_root, worktree = _worktree(factory_root, job)
    adapter = load_approved_adapter(factory_root, project_root)
    started, _, _ = _last_baseline(events)
    if started is None or adapter.revision_id != started["adapter_revision_id"]:
        raise FactoryError("the adapter changed since the accepted baseline")
    config = _load_model(factory_root / "config.json", FactoryConfig)
    secret_names = _validate_secret_env_vars(config)
    environment = capture_environment(adapter, worktree, secret_names)
    if _sha256(_canonical(environment)) != g0["environment_sha256"]:
        raise FactoryError("the environment changed since the accepted baseline")
    _check_worktree_candidate(worktree, job_dir, g0, g1)
    return project_root, worktree, adapter, secret_names, environment


def _validate_red_report(stdout, request, config):
    try:
        return _check_red_report(stdout, request, config)
    except (TypeError, KeyError, AttributeError) as error:
        raise ValueError(f"malformed report: {error!r}") from error


def _check_red_report(stdout, request, config):
    try:
        report = json.loads(
            stdout.decode("utf-8"),
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError) as error:
        raise ValueError(f"adapter output is not exactly one JSON object: {error}") from error
    if not isinstance(report, dict) or set(report) != ADAPTER_REPORT_KEYS:
        raise ValueError("report fields are missing or unrecognized")
    if type(report["schema_version"]) is not int or report["schema_version"] != 2:
        raise ValueError("unsupported report schema")
    for field in (
        "job_id",
        "attempt_id",
        "mode",
        "head_sha",
        "request_sha256",
        "manifest_sha256",
    ):
        if report[field] != request[field]:
            raise ValueError(f"report {field} does not match the request")
    if report["discovery_complete"] is not True:
        raise ValueError("test discovery is incomplete")
    if report["selected_ids"] != request["selected_ids"] or report["excluded_ids"] != []:
        raise ValueError("report selection does not match the approved tests")
    _unique_ids(report["selected_ids"], "selected_ids")
    discovered = _unique_ids(report["discovered_ids"], "discovered_ids")
    if sorted(discovered) != request["selected_ids"]:
        raise ValueError("discovered tests differ from the approved tests")
    _check_checks_and_tests(report, config, discovered)
    configured = {check.id: check for check in config.checks}
    for check in report["checks"]:
        if check["exit_code"] not in configured[check["id"]].completed_exit_codes:
            raise ValueError(f"check {check['id']} did not complete")
        if configured[check["id"]].kind != "test" and check["status"] != "PASS":
            raise ValueError(f"check {check['id']} did not pass")
    for test in report["tests"]:
        if test["outcome"] != "ASSERTION_FAILURE":
            raise ValueError(f"test {test['id']} is not a red assertion failure")
    return report


def _red(factory_root, job_dir, current, job, g0, g1, ids, context):
    project_root, worktree, adapter, secret_names, environment = context
    base = g1["job_base_sha"]
    attempt_id = str(uuid4())
    red_root = _reject_job_paths(job_dir, "red")
    red_root.mkdir(exist_ok=True)
    directory = red_root / attempt_id
    directory.mkdir()
    manifest = _read_regular(job_dir / g1["manifest_path"], ConfigurationError)
    request = {
        "schema_version": 2,
        "job_id": job.job_id,
        "attempt_id": attempt_id,
        "mode": "red",
        "head_sha": base,
        "adapter_sha256": adapter.adapter_sha256,
        "selected_ids": ids,
        "excluded_ids": [],
        "manifest_path": str((job_dir / g1["manifest_path"]).resolve()),
        "manifest_sha256": g1["manifest_sha256"],
    }
    request["request_sha256"] = _request_hash(request)
    request_path = directory.resolve() / "request.json"
    environment_sha256 = _sha256(_canonical(environment))
    _write_new(request_path, _canonical(request))
    _write_new(directory / "environment.json", _canonical(environment))
    started_at = _timestamp()
    clock = time.monotonic()
    updated = job.model_copy(update={"updated_at": started_at})
    persisted = _append_event(
        job_dir,
        current,
        updated,
        "RED_STARTED",
        "Baseline-red run started",
        {
            "attempt_id": attempt_id,
            "g1_seq": g1["seq"],
            "base_sha": base,
            "request_path": f"red/{attempt_id}/request.json",
            "request_sha256": request["request_sha256"],
            "manifest_sha256": g1["manifest_sha256"],
            "environment_path": f"red/{attempt_id}/environment.json",
            "environment_sha256": environment_sha256,
        },
    )
    current, job, red_started = {**current, **persisted}, updated, persisted["last_event"]

    diagnostics = []
    run = None
    try:
        run = run_approved_adapter(
            factory_root,
            project_root,
            ["--mode", "red", "--request", str(request_path)],
            worktree,
            adapter.revision_id,
        )
    except (ConfigurationError, FactoryError, OSError) as error:
        diagnostics.append(f"adapter could not run: {error}")
    stdout = run.stdout if run else b""
    stderr = run.stderr if run else b""
    _write_new(directory / "adapter.stdout", stdout)
    _write_new(directory / "adapter.stderr", stderr)

    adapter_report = None
    if run is not None:
        if run.error:
            diagnostics.append(f"adapter failed: {run.error}")
        elif run.exit_code != 0:
            diagnostics.append(f"adapter exited with code {run.exit_code}")
        else:
            try:
                adapter_report = _validate_red_report(stdout, request, adapter.config)
            except ValueError as error:
                diagnostics.append(f"invalid adapter report: {error}")

    after_head = base
    try:
        after_head = _head(worktree)
        if after_head != base:
            diagnostics.append(f"HEAD changed during the run: {base} -> {after_head}")
        else:
            _check_worktree_candidate(worktree, job_dir, g0, g1)
    except (ConfigurationError, FactoryError, OSError) as error:
        diagnostics.append(f"worktree changed during the run: {error}")
    try:
        if _read_regular(request_path) != _canonical(request):
            diagnostics.append("request changed during the run")
        if _read_regular(job_dir / g1["manifest_path"]) != manifest:
            diagnostics.append("manifest changed during the run")
    except (FactoryError, OSError) as error:
        diagnostics.append(f"inputs changed during the run: {error}")
    try:
        after = capture_environment(adapter, worktree, secret_names)
        if _sha256(_canonical(after)) != environment_sha256:
            diagnostics.append("environment identity changed during the run")
    except FactoryError as error:
        diagnostics.append(f"cannot verify the environment after the run: {error}")

    configured = {check.id: check for check in adapter.config.checks}
    checks = tests = []
    if adapter_report is not None:
        checks = [
            {
                "id": check["id"],
                "kind": check["kind"],
                "required": configured[check["id"]].required,
                "status": check["status"],
                "exit_code": check["exit_code"],
            }
            for check in adapter_report["checks"]
        ]
        tests = adapter_report["tests"]
    outcome = "RED" if adapter_report is not None and not diagnostics else "BLOCKED"
    report = {
        "schema_version": 2,
        "gate_type": "baseline_red",
        "job_id": job.job_id,
        "attempt_id": attempt_id,
        "g1_seq": g1["seq"],
        "job_base_sha": base,
        "head_sha": after_head,
        "manifest_sha256": g1["manifest_sha256"],
        "candidate_paths": g1["candidate_paths"],
        "started_at": started_at,
        "completed_at": _timestamp(),
        "duration_ms": int((time.monotonic() - clock) * 1000),
        "inputs": {
            "adapter_sha256": adapter.adapter_sha256,
            "environment_sha256": environment_sha256,
            "request_sha256": request["request_sha256"],
        },
        "checks": checks,
        "tests": tests,
        "diagnostics": diagnostics,
        "logs": {"stdout": "adapter.stdout", "stderr": "adapter.stderr"},
        "log_sha256": {"stdout": _sha256(stdout), "stderr": _sha256(stderr)},
        "adapter": {
            "revision_id": adapter.revision_id,
            "exit_code": run.exit_code if run else None,
        },
        "outcome": outcome,
    }
    report_bytes = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _write_new(directory / "red-report.json", report_bytes)
    timestamp = _timestamp()
    updated = job.model_copy(
        update={
            "state": "TESTS_RED_OK" if outcome == "RED" else "TESTS_WRITTEN",
            "resume_state": None,
            "updated_at": timestamp,
        }
    )
    details = {
        "attempt_id": attempt_id,
        "started_seq": red_started["seq"],
        "g1_seq": g1["seq"],
        "base_sha": base,
        "request_path": f"red/{attempt_id}/request.json",
        "request_sha256": request["request_sha256"],
        "environment_sha256": environment_sha256,
        "report_path": f"red/{attempt_id}/red-report.json",
        "report_sha256": _sha256(report_bytes),
        "outcome": outcome,
    }
    persisted = _append_event(
        job_dir, current, updated, "RED_COMPLETED", f"Baseline-red run {outcome}", details
    )
    summary = {
        "outcome": outcome,
        "attempt_id": attempt_id,
        "report_path": details["report_path"],
        "report_sha256": details["report_sha256"],
        "diagnostics": diagnostics,
    }
    return {**current, **persisted}, updated, persisted["last_event"], summary


def _status_entries(worktree):
    raw = _git(worktree, "status", "--porcelain", "-z", "--untracked-files=all")
    return [item for item in raw.split(b"\0") if item]


def _require_exact_state(worktree, base, hashes):
    if _head(worktree) != base:
        raise FactoryError("HEAD moved away from the job base")
    seen = {}
    for entry in _status_entries(worktree):
        status, path = entry[:2].decode("ascii", "replace"), entry[3:].decode("utf-8", "replace")
        if status not in {"??", "A "} or path not in hashes or path in seen:
            raise FactoryError(f"unexpected worktree state: {status} {path}")
        seen[path] = status
    if set(seen) != set(hashes):
        raise FactoryError("the worktree does not contain exactly the approved test files")
    for path, digest in hashes.items():
        target = worktree / path
        if target.is_symlink() or not target.is_file() or _sha256(target.read_bytes()) != digest:
            raise FactoryError(f"approved test file changed: {path}")


def _verify_commit(worktree, sha, base, hashes):
    if COMMIT_SHA.fullmatch(sha) is None:
        raise FactoryError("checkpoint is not a full commit SHA")
    parents = _git(worktree, "rev-list", "--parents", "-n", "1", sha).decode().split()
    if parents != [sha, base]:
        raise FactoryError("checkpoint must be a single commit directly on the job base")
    tokens = [
        item.decode("utf-8")
        for item in _git(
            worktree, "diff", "--name-status", "--no-renames", "-z", base, sha
        ).split(b"\0")
        if item
    ]
    pairs = sorted(zip(tokens[0::2], tokens[1::2]))
    if len(tokens) % 2 or pairs != sorted(("A", path) for path in hashes):
        raise FactoryError("checkpoint does not add exactly the approved test files")
    for path, digest in hashes.items():
        listing = _git(worktree, "ls-tree", "-z", sha, "--", path).decode("utf-8").rstrip("\0")
        meta, _, name = listing.partition("\t")
        fields = meta.split()
        if name != path or len(fields) != 3 or fields[1] != "blob" or fields[0] not in {
            "100644",
            "100755",
        }:
            raise FactoryError(f"checkpoint entry is not a regular file: {path}")
        if _sha256(_git(worktree, "cat-file", "blob", f"{sha}:{path}")) != digest:
            raise FactoryError(f"checkpoint content differs from the approved test: {path}")


def _checkpoint(job_dir, current, job, worktree, g1, red_event, intent):
    base = g1["job_base_sha"]
    paths = g1["candidate_paths"]
    hashes = {item["path"]: item["sha256"] for item in paths}
    if intent is None:
        updated = job.model_copy(update={"updated_at": _timestamp()})
        persisted = _append_event(
            job_dir,
            current,
            updated,
            "CHECKPOINT_STARTED",
            "Test checkpoint commit started",
            {
                "checkpoint_id": str(uuid4()),
                "g1_seq": g1["seq"],
                "red_attempt_id": red_event["attempt_id"],
                "red_report_sha256": red_event["report_sha256"],
                "parent_sha": base,
                "paths": paths,
            },
        )
        current, job, intent = {**current, **persisted}, updated, persisted["last_event"]
    head = _head(worktree)
    if head == base:
        _require_exact_state(worktree, base, hashes)
        _git(worktree, "-c", "core.autocrlf=false", "add", "--", *sorted(hashes))
        _commit(worktree, f"test: add approved baseline-red tests for job {job.job_id}")
        head = _head(worktree)
    _verify_commit(worktree, head, base, hashes)
    if _status_entries(worktree):
        raise FactoryError("the worktree is not clean after the checkpoint commit")
    updated = job.model_copy(update={"updated_at": _timestamp()})
    details = {
        "checkpoint_id": intent["checkpoint_id"],
        "intent_seq": intent["seq"],
        "checkpoint_sha": head,
        "gate_base_sha": head,
        "parent_sha": base,
        "paths": paths,
    }
    persisted = _append_event(
        job_dir,
        current,
        updated,
        "CHECKPOINT_COMPLETED",
        "Test checkpoint commit completed",
        details,
    )
    return {**current, **persisted}, {
        key: details[key] for key in ("checkpoint_id", "checkpoint_sha", "gate_base_sha", "parent_sha")
    }


def _summary(current, result):
    return {
        **result,
        "job": current["job"],
        "last_event": current["last_event"],
    }


def _progress(factory_root, job_id, job_dir, supplied, fresh, result):
    current = _read_job_contents(job_dir, job_id)
    job = JobRecord.model_validate(current["job"])
    _, events = _read_event_log(job_dir / "events.jsonl", job_id)
    if current.get("workflow_version") != 2 or job.state not in {"TESTS_WRITTEN", "TESTS_RED_OK"}:
        raise FactoryError("red requires a workflow 2 job in TESTS_WRITTEN or TESTS_RED_OK")
    g1 = _latest_g1(events)
    later = events[g1["seq"]:]
    g0, valid = _g0_status(events)
    if g0 is None or not valid or g0["g0_id"] != g1["g0_id"]:
        raise FactoryError("G0 is missing or invalidated by a later baseline attempt")
    stored = _read_regular(job_dir / g1["manifest_path"], ConfigurationError)
    if supplied != stored:
        raise ConfigurationError("the manifest must be byte-identical to the approved G1 manifest")
    factory_root = Path(factory_root).resolve()

    if job.state == "TESTS_WRITTEN":
        started = [
            item
            for item in later
            if item["type"] == "RED_STARTED"
        ]
        completed_ids = {
            item["attempt_id"]
            for item in later
            if item["type"] == "RED_COMPLETED"
        }
        unresolved = [item for item in started if item["attempt_id"] not in completed_ids]
        if unresolved:
            raise FactoryError(
                f"red attempt {unresolved[-1]['attempt_id']} has no completion; "
                "automatic recovery cannot prove termination. Operator decision required: "
                "confirm that every adapter descendant has terminated; the job remains blocked"
            )
        try:
            context = _preflight(factory_root, job_dir, job, events, g0, g1)
        except (ConfigurationError, FactoryError) as error:
            if fresh:
                return _summary(
                    current, {**result, "red": {"outcome": "NOT_STARTED", "message": str(error)}}
                )
            raise
        current, job, red_event, red = _red(
            factory_root, job_dir, current, job, g0, g1, _manifest_ids(stored), context
        )
        result = {**result, "red": red}
        if red["outcome"] != "RED":
            return _summary(current, result)
        worktree, intent = context[1], None
    else:
        reds = [item for item in later if item["type"] == "RED_COMPLETED"]
        starts = [item for item in later if item["type"] == "CHECKPOINT_STARTED"]
        if any(item["type"] == "CHECKPOINT_COMPLETED" for item in later):
            raise FactoryError("the test checkpoint is already completed")
        red_event = reds[-1]
        intent = starts[-1] if starts else None
        _, worktree = _worktree(factory_root, job)
        result = {
            **result,
            "red": {
                "outcome": "RED",
                "attempt_id": red_event["attempt_id"],
                "report_path": red_event["report_path"],
                "report_sha256": red_event["report_sha256"],
                "diagnostics": [],
            },
        }
    current, checkpoint = _checkpoint(job_dir, current, job, worktree, g1, red_event, intent)
    return _summary(current, {**result, "checkpoint": checkpoint})


def prepare_tests(factory_root, job_id, manifest_path, approved):
    if not approved:
        raise ConfigurationError("G1 approval requires explicit --approve")
    supplied = _read_input(manifest_path, "test manifest")
    job_id, job_dir = _job_location(factory_root, job_id)
    with _job_lock(job_dir):
        state = _read_job_contents(job_dir, job_id)["job"]["state"]
    fresh = state == "SPEC_APPROVED"
    result = {}
    if fresh:
        result = approve_g1(Path(factory_root), job_id, manifest_path, approved)
    with _job_lock(job_dir):
        return _progress(factory_root, job_id, job_dir, supplied, fresh, result)


def require_verified_checkpoint(factory_root, job_dir, current, events):
    """Return CHECKPOINT_COMPLETED after re-verifying the commit; call under the job lock."""
    job = JobRecord.model_validate(current["job"])
    approvals = [item for item in events if item["type"] == "G1_APPROVED"]
    done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
    if current.get("workflow_version") != 2 or not approvals or not done:
        raise FactoryError("a completed test checkpoint is required first")
    event = done[-1]
    if event["seq"] < approvals[-1]["seq"]:
        raise FactoryError("a completed test checkpoint is required first")
    _, worktree = _worktree(Path(factory_root).resolve(), job)
    _verify_commit(
        worktree,
        event["checkpoint_sha"],
        event["parent_sha"],
        {item["path"]: item["sha256"] for item in event["paths"]},
    )
    ancestor = subprocess.run(
        ["git", "merge-base", "--is-ancestor", event["checkpoint_sha"], "HEAD"],
        cwd=worktree,
        capture_output=True,
    )
    if ancestor.returncode:
        raise FactoryError("the test checkpoint is no longer part of the job branch")
    return event


def _check_red_artifacts(job_dir, event, g0, g1, ids, job_id):
    attempt_id = event["attempt_id"]
    directory = f"red/{attempt_id}"
    _expect(
        isinstance(attempt_id, str)
        and _uuid(attempt_id) is not None
        and str(_uuid(attempt_id)) == attempt_id
        and event["g1_seq"] == g1["seq"]
        and event["base_sha"] == g1["job_base_sha"]
        and event["request_path"] == f"{directory}/request.json"
        and event["report_path"] == f"{directory}/red-report.json"
        and event["outcome"] in {"RED", "BLOCKED"},
        job_id,
        "red event",
    )
    root = _reject_job_paths(job_dir, "red", attempt_id)
    request_bytes = _read_regular(root / "request.json", ConfigurationError)
    report_bytes = _read_regular(root / "red-report.json", ConfigurationError)
    _expect(
        _sha256(report_bytes) == event["report_sha256"],
        job_id,
        "red report hash",
    )
    try:
        request = json.loads(
            request_bytes,
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
        report = json.loads(
            report_bytes,
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except ValueError as error:
        raise ConfigurationError(f"invalid red artifact for job {job_id}: {error}") from error
    _expect(
        isinstance(request, dict)
        and set(request) == REQUEST_KEYS
        and request_bytes == _canonical(request)
        and request["request_sha256"] == event["request_sha256"] == _request_hash(request)
        and request["schema_version"] == 2
        and request["job_id"] == job_id
        and request["attempt_id"] == attempt_id
        and request["mode"] == "red"
        and request["head_sha"] == g1["job_base_sha"]
        and request["selected_ids"] == ids
        and request["excluded_ids"] == []
        and request["manifest_sha256"] == g1["manifest_sha256"]
        and isinstance(request["manifest_path"], str)
        and Path(request["manifest_path"]).as_posix().endswith("/" + g1["manifest_path"])
        and isinstance(request["adapter_sha256"], str)
        and SHA256.fullmatch(request["adapter_sha256"]) is not None,
        job_id,
        "red request",
    )
    environment = _read_regular(root / "environment.json", ConfigurationError)
    logs = report.get("log_sha256") if isinstance(report, dict) else None
    _expect(
        isinstance(report, dict)
        and set(report) == REPORT_KEYS
        and report_bytes
        == (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
        and report["gate_type"] == "baseline_red"
        and report["schema_version"] == 2
        and report["job_id"] == job_id
        and report["attempt_id"] == attempt_id
        and report["g1_seq"] == g1["seq"]
        and report["job_base_sha"] == g1["job_base_sha"]
        and report["manifest_sha256"] == g1["manifest_sha256"]
        and report["candidate_paths"] == g1["candidate_paths"]
        and report["outcome"] == event["outcome"]
        and isinstance(report["inputs"], dict)
        and report["inputs"].get("request_sha256") == request["request_sha256"]
        and report["inputs"].get("environment_sha256") == _sha256(environment)
        and report["logs"] == {"stdout": "adapter.stdout", "stderr": "adapter.stderr"}
        and isinstance(logs, dict)
        and set(logs) == {"stdout", "stderr"}
        and logs["stdout"] == _sha256(_read_regular(root / "adapter.stdout", ConfigurationError))
        and logs["stderr"] == _sha256(_read_regular(root / "adapter.stderr", ConfigurationError))
        and isinstance(report["diagnostics"], list)
        and all(isinstance(item, str) for item in report["diagnostics"]),
        job_id,
        "red report",
    )
    if event["outcome"] == "RED":
        _expect(
            report["diagnostics"] == []
            and report["inputs"]["environment_sha256"] == g0["environment_sha256"]
            and isinstance(report["tests"], list)
            and sorted(test.get("id") for test in report["tests"]) == ids
            and all(test.get("outcome") == "ASSERTION_FAILURE" for test in report["tests"]),
            job_id,
            "red result",
        )
    else:
        _expect(bool(report["diagnostics"]), job_id, "blocked red diagnostics")


def validate_red_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    kind = event["type"]
    fields = {
        "RED_STARTED": RED_STARTED_FIELDS,
        "RED_COMPLETED": RED_FIELDS,
        "CHECKPOINT_STARTED": STARTED_FIELDS,
        "CHECKPOINT_COMPLETED": COMPLETED_FIELDS,
    }[kind]
    required = "TESTS_WRITTEN" if kind in {"RED_STARTED", "RED_COMPLETED"} else "TESTS_RED_OK"
    approvals = [item for item in events if item["type"] == "G1_APPROVED"]
    g0, valid = _g0_status(events)
    _expect(
        workflow_version == 2
        and job.state == required
        and job.worktree_status == "attached"
        and set(event) == EVENT_KEYS | fields
        and bool(approvals)
        and g0 is not None
        and valid
        and g0["g0_id"] == approvals[-1]["g0_id"],
        job_id,
        "red event",
    )
    g1 = approvals[-1]
    later = events[g1["seq"]:]
    expected_state = (
        "TESTS_RED_OK"
        if kind == "RED_COMPLETED" and event["outcome"] == "RED"
        else required
    )
    _expect(
        event_job
        == job.model_copy(
            update={
                "state": expected_state,
                "resume_state": None,
                "updated_at": event_job.updated_at,
            }
        ),
        job_id,
        "red event job",
    )
    stored = _read_regular(job_dir / g1["manifest_path"], ConfigurationError)
    ids = _manifest_ids(stored)
    if kind == "RED_STARTED":
        attempt_id = event["attempt_id"]
        _expect(
            isinstance(attempt_id, str)
            and _uuid(attempt_id) is not None
            and str(_uuid(attempt_id)) == attempt_id,
            job_id,
            "red attempt ID",
        )
        directory = f"red/{attempt_id}"
        previous_starts = [
            item
            for item in later
            if item["type"] == "RED_STARTED"
        ]
        completed_ids = {
            item["attempt_id"]
            for item in later
            if item["type"] == "RED_COMPLETED"
        }
        root = _reject_job_paths(job_dir, "red", attempt_id)
        request = _read_regular(root / "request.json", ConfigurationError)
        environment = _read_regular(root / "environment.json", ConfigurationError)
        try:
            request_value = json.loads(
                request,
                object_pairs_hook=_strict_json_object,
                parse_constant=_reject_json_constant,
            )
            environment_value = json.loads(
                environment,
                object_pairs_hook=_strict_json_object,
                parse_constant=_reject_json_constant,
            )
        except ValueError as error:
            raise ConfigurationError(
                f"invalid red start artifact for job {job_id}: {error}"
            ) from error
        _expect(
            all(item["attempt_id"] != attempt_id for item in previous_starts)
            and all(item["attempt_id"] in completed_ids for item in previous_starts)
            and event["g1_seq"] == g1["seq"]
            and event["base_sha"] == g1["job_base_sha"]
            and event["manifest_sha256"] == g1["manifest_sha256"]
            and event["request_path"] == f"{directory}/request.json"
            and event["environment_path"] == f"{directory}/environment.json"
            and isinstance(request_value, dict)
            and set(request_value) == REQUEST_KEYS
            and request == _canonical(request_value)
            and request_value["request_sha256"] == event["request_sha256"]
            and request_value["request_sha256"] == _request_hash(request_value)
            and request_value["job_id"] == job_id
            and request_value["attempt_id"] == attempt_id
            and request_value["mode"] == "red"
            and request_value["head_sha"] == g1["job_base_sha"]
            and request_value["manifest_sha256"] == g1["manifest_sha256"]
            and request_value["selected_ids"] == ids
            and request_value["excluded_ids"] == []
            and request_value["manifest_path"]
            == str((job_dir / g1["manifest_path"]).resolve())
            and isinstance(request_value["adapter_sha256"], str)
            and SHA256.fullmatch(request_value["adapter_sha256"]) is not None
            and environment == _canonical(environment_value)
            and event["environment_sha256"]
            == g0["environment_sha256"]
            == _sha256(environment),
            job_id,
            "red start",
        )
        return
    if kind == "RED_COMPLETED":
        starts = [
            item
            for item in events
            if item["type"] == "RED_STARTED" and item["attempt_id"] == event["attempt_id"]
        ]
        _expect(
            len(starts) == 1
            and events[-1]["seq"] == starts[0]["seq"]
            and event["started_seq"] == starts[0]["seq"]
            and all(
                starts[0][key] == event[completion_key]
                for key, completion_key in (
                    ("g1_seq", "g1_seq"),
                    ("base_sha", "base_sha"),
                    ("request_path", "request_path"),
                    ("request_sha256", "request_sha256"),
                )
            )
            and event["environment_sha256"] == starts[0]["environment_sha256"]
            and not any(
                item["type"] == "RED_COMPLETED"
                and item["attempt_id"] == event["attempt_id"]
                for item in events
            ),
            job_id,
            "red start binding",
        )
        _check_red_artifacts(job_dir, event, g0, g1, ids, job_id)
        return
    reds = [item for item in later if item["type"] == "RED_COMPLETED"]
    _expect(
        bool(reds)
        and reds[-1]["outcome"] == "RED"
        and not any(item["type"] == "CHECKPOINT_COMPLETED" for item in later)
        and event["parent_sha"] == g1["job_base_sha"]
        and event["paths"] == g1["candidate_paths"],
        job_id,
        "checkpoint binding",
    )
    starts = [item for item in later if item["type"] == "CHECKPOINT_STARTED"]
    if kind == "CHECKPOINT_STARTED":
        _expect(
            not starts
            and event["g1_seq"] == g1["seq"]
            and event["red_attempt_id"] == reds[-1]["attempt_id"]
            and event["red_report_sha256"] == reds[-1]["report_sha256"]
            and isinstance(event["checkpoint_id"], str)
            and _uuid(event["checkpoint_id"]) is not None
            and str(_uuid(event["checkpoint_id"])) == event["checkpoint_id"],
            job_id,
            "checkpoint intent",
        )
        return
    _expect(
        len(starts) == 1
        and event["checkpoint_id"] == starts[0]["checkpoint_id"]
        and event["intent_seq"] == starts[0]["seq"]
        and isinstance(event["checkpoint_sha"], str)
        and COMMIT_SHA.fullmatch(event["checkpoint_sha"]) is not None
        and event["gate_base_sha"] == event["checkpoint_sha"]
        and event["checkpoint_sha"] != event["parent_sha"],
        job_id,
        "checkpoint completion",
    )
