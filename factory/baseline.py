import getpass
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

from .adapter import (
    SHA256,
    _canonical,
    _parse_json,
    _read_regular,
    _sha256,
    _write_new,
    load_approved_adapter,
    run_approved_adapter,
)
from .gate import _validate_secret_env_vars
from .job import (
    ConfigurationError,
    FactoryConfig,
    FactoryError,
    JobRecord,
    _job_location,
    _job_lock,
    _load_model,
    _read_event_log,
    _read_job_contents,
    _reject_json_constant,
    _run_git,
    _strict_json_object,
    _validate_job_project,
    _validate_registered_worktree,
    _worktree_entries,
    _worktree_path,
)
from .job import _record_slice_event as _record_job_event

COMMIT_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
CHECK_STATUSES = {"PASS", "FAIL", "SKIPPED", "NOT_EXECUTED"}
TEST_OUTCOMES = {"PASS", "ASSERTION_FAILURE", "ERROR", "SKIPPED", "NOT_EXECUTED"}
FAILURE_CATEGORIES = {"ASSERTION_FAILURE": "assertion", "ERROR": "error"}
EVENT_KEYS = {"seq", "ts", "job_id", "type", "actor", "reason", "data"}
EVENT_FIELDS = {
    "BASELINE_STARTED": {
        "attempt_id",
        "candidate_sha",
        "adapter_revision_id",
        "adapter_sha256",
        "config_sha256",
        "environment_sha256",
        "request_sha256",
    },
    "BASELINE_COMPLETED": {
        "attempt_id",
        "candidate_sha",
        "report_path",
        "report_sha256",
        "verdict",
    },
    "BASELINE_ACCEPTED": {
        "attempt_id",
        "report_sha256",
        "candidate_sha",
        "disposition",
        "approval_ids",
    },
    "EXCEPTION_APPROVED": {
        "approval_id",
        "attempt_id",
        "report_sha256",
        "candidate_sha",
        "environment_sha256",
        "test_id",
        "category",
        "fingerprint",
    },
    "EXCEPTION_INVALIDATED": {
        "approval_id",
        "observed_attempt_id",
        "observed_report_sha256",
        "test_id",
    },
}
FINGERPRINT_KEYS = {"version", "sha256", "evidence", "normalized_evidence"}
REQUEST_KEYS = {
    "schema_version",
    "job_id",
    "attempt_id",
    "mode",
    "head_sha",
    "adapter_sha256",
    "selected_ids",
    "excluded_ids",
    "manifest_path",
    "manifest_sha256",
    "request_sha256",
}
ADAPTER_REPORT_KEYS = {
    "schema_version",
    "job_id",
    "attempt_id",
    "mode",
    "head_sha",
    "request_sha256",
    "manifest_sha256",
    "discovery_complete",
    "selected_ids",
    "excluded_ids",
    "discovered_ids",
    "checks",
    "tests",
}
GATE_REPORT_KEYS = {
    "schema_version",
    "gate_type",
    "job_id",
    "attempt_id",
    "feature_ids",
    "slice_id",
    "candidate_sha",
    "job_base_sha",
    "gate_base_sha",
    "comparison_base_sha",
    "head_sha",
    "started_at",
    "completed_at",
    "duration_ms",
    "inputs",
    "checks",
    "tests",
    "acceptance_criteria",
    "exceptions",
    "baseline_comparison",
    "scope",
    "protected_paths",
    "logs",
    "log_sha256",
    "risk",
    "discovery",
    "diagnostics",
    "adapter",
    "verdict",
}


def _timestamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _valid_id(value):
    return (
        isinstance(value, str)
        and value != ""
        and value == value.strip()
        and re.search(r"[\x00-\x1f\x7f]", value) is None
    )


def _unique_ids(value, label):
    if (
        not isinstance(value, list)
        or not all(_valid_id(item) for item in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{label} must be a list of unique non-empty IDs")
    return value


def _git_status(worktree):
    return _run_git(
        worktree,
        ["status", "--porcelain", "--untracked-files=all"],
        "check baseline worktree",
    )


def _git_head(worktree):
    head = _run_git(worktree, ["rev-parse", "--verify", "HEAD^{commit}"], "resolve HEAD")
    if not COMMIT_SHA.fullmatch(head):
        raise FactoryError("HEAD is not a full commit SHA")
    return head


def _executable_identity(name, worktree, environment):
    if not Path(name).is_absolute() and os.path.basename(name) != name:
        raise FactoryError(f"declared executable must be a name or absolute path: {name}")
    located = shutil.which(name)
    if located is None:
        raise FactoryError(f"declared executable not found: {name}")
    try:
        path = Path(located).resolve(strict=True)
        content = path.read_bytes()
        result = subprocess.run(
            [str(path), "--version"],
            cwd=worktree,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=60,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise FactoryError(f"cannot identify executable {name}: {error}") from error
    version = (result.stdout + result.stderr).decode("utf-8", errors="replace").strip()
    if result.returncode or not version:
        raise FactoryError(f"cannot determine the version of executable {name}")
    return {
        "name": name,
        "path": str(path),
        "sha256": _sha256(content),
        "version": version,
    }


def _identity_file(worktree, relative):
    root = worktree.resolve()
    expected = root.joinpath(*PurePosixPath(relative).parts)
    try:
        resolved = (worktree / relative).resolve(strict=True)
        if (
            os.path.normcase(str(resolved)) != os.path.normcase(str(expected))
            or not resolved.is_file()
        ):
            raise FactoryError(f"unsafe environment identity file: {relative}")
        return {"path": relative, "sha256": _sha256(resolved.read_bytes())}
    except (OSError, RuntimeError) as error:
        raise FactoryError(f"cannot read environment identity file {relative}: {error}") from error


def capture_environment(adapter, worktree, secret_names):
    environment = os.environ.copy()
    for name in secret_names:
        environment.pop(name, None)
    configured = adapter.config.environment
    return {
        "schema_version": 2,
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
        },
        "interpreter": _executable_identity(configured.interpreter, worktree, environment),
        "factory_interpreter": _executable_identity(sys.executable, worktree, environment),
        "tools": [
            _executable_identity(tool, worktree, environment) for tool in configured.tools
        ],
        "adapter_sha256": adapter.adapter_sha256,
        "config_sha256": adapter.config_sha256,
        "files": [_identity_file(worktree, relative) for relative in configured.files],
    }


def _validate_adapter_report(stdout, request, config):
    try:
        return _check_adapter_report(stdout, request, config)
    except (TypeError, KeyError, AttributeError) as error:
        raise ValueError(f"malformed report: {error!r}") from error


def _check_adapter_report(stdout, request, config):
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
    for field in ("job_id", "attempt_id", "mode", "head_sha", "request_sha256"):
        if report[field] != request[field]:
            raise ValueError(f"report {field} does not match the request")
    if report["manifest_sha256"] is not None:
        raise ValueError("a full report must not carry a manifest hash")
    if report["discovery_complete"] is not True:
        raise ValueError("test discovery is incomplete")
    if _unique_ids(report["selected_ids"], "selected_ids") or _unique_ids(
        report["excluded_ids"], "excluded_ids"
    ):
        raise ValueError("a full report must not select or exclude tests")
    discovered = _unique_ids(report["discovered_ids"], "discovered_ids")
    return _check_checks_and_tests(report, config, discovered)


def _check_checks_and_tests(report, config, discovered):
    configured = {check.id: check for check in config.checks}
    checks = report["checks"]
    if not isinstance(checks, list) or any(
        not isinstance(check, dict) or set(check) != {"id", "kind", "status", "exit_code"}
        for check in checks
    ):
        raise ValueError("checks are malformed")
    if sorted(check["id"] for check in checks if isinstance(check["id"], str)) != sorted(
        configured
    ) or len(checks) != len(configured):
        raise ValueError("report must contain each configured check exactly once")
    statuses = {}
    for check in checks:
        expected = configured[check["id"]]
        exit_code = check["exit_code"]
        if (
            check["kind"] != expected.kind
            or check["status"] not in CHECK_STATUSES
            or not (exit_code is None or type(exit_code) is int)
            or (check["status"] == "PASS" and exit_code not in expected.completed_exit_codes)
        ):
            raise ValueError(f"check {check['id']} is inconsistent with the approved config")
        statuses[check["id"]] = check["status"]

    tests = report["tests"]
    if not isinstance(tests, list) or any(
        not isinstance(test, dict) or set(test) != {"id", "check_id", "outcome", "failure"}
        for test in tests
    ):
        raise ValueError("tests are malformed")
    if [test["id"] for test in tests if _valid_id(test["id"])] != [
        test["id"] for test in tests
    ] or sorted(test["id"] for test in tests) != sorted(discovered):
        raise ValueError("every discovered test must have exactly one result")
    for test in tests:
        expected_check = configured.get(test["check_id"]) if isinstance(
            test["check_id"], str
        ) else None
        if expected_check is None or expected_check.kind != "test":
            raise ValueError(f"test {test['id']} has no declared test check")
        outcome, failure = test["outcome"], test["failure"]
        if outcome not in TEST_OUTCOMES:
            raise ValueError(f"test {test['id']} has an unknown outcome")
        if outcome in FAILURE_CATEGORIES:
            if (
                not isinstance(failure, dict)
                or set(failure) != {"category", "evidence"}
                or failure["category"] != FAILURE_CATEGORIES[outcome]
                or not isinstance(failure["evidence"], str)
                or not failure["evidence"].strip()
            ):
                raise ValueError(f"test {test['id']} has an inconsistent failure")
            if statuses[test["check_id"]] == "PASS":
                raise ValueError(f"check {test['check_id']} passed despite a failed test")
        elif failure is not None:
            raise ValueError(f"test {test['id']} has an inconsistent failure")
    return report


def _expect(condition, job_id, what):
    if not condition:
        raise ConfigurationError(f"invalid baseline {what} for job {job_id}")


def _attempt_dir(job_dir, attempt_id, job_id):
    _expect(
        isinstance(attempt_id, str) and str(_uuid(attempt_id)) == attempt_id,
        job_id,
        "attempt ID",
    )
    gate_dir = job_dir / "gate"
    directory = gate_dir / attempt_id
    _expect(
        not gate_dir.is_symlink()
        and not directory.is_symlink()
        and directory.is_dir(),
        job_id,
        "attempt directory",
    )
    return directory


def _uuid(value):
    try:
        return UUID(value)
    except ValueError:
        return None


def _canonical_artifact(path, job_id, what):
    content = _read_regular(path, ConfigurationError)
    value = _parse_json(content, ConfigurationError, what)
    _expect(content == _canonical(value) and isinstance(value, dict), job_id, what)
    return value


def _request_hash(request):
    return _sha256(_canonical({k: v for k, v in request.items() if k != "request_sha256"}))


def _fingerprint(evidence, worktree_root):
    normalized = (
        evidence.replace("\r\n", "\n").replace("\r", "\n").replace(worktree_root, "<WORKTREE>")
    )
    return {
        "version": 1,
        "sha256": _sha256(normalized.encode("utf-8")),
        "evidence": evidence,
        "normalized_evidence": normalized,
    }


def _waivable_failures(report):
    """Return the assertion failures of a clean failed attempt, or raise ValueError."""
    if (
        report.get("verdict") != "FAIL"
        or report.get("diagnostics") != []
        or report.get("discovery", {}).get("complete") is not True
    ):
        raise ValueError("the attempt is not a clean failure")
    tests = report["tests"]
    if any(test["outcome"] not in {"PASS", "ASSERTION_FAILURE"} for test in tests):
        raise ValueError("the attempt has a failure that cannot be waived")
    failures = [test for test in tests if test["outcome"] == "ASSERTION_FAILURE"]
    for check in report["checks"]:
        if check["status"] == "PASS" or not check["required"]:
            continue
        if (
            check["kind"] != "test"
            or check["status"] != "FAIL"
            or check.get("runner_completed") is not True
            or not any(test["check_id"] == check["id"] for test in failures)
        ):
            raise ValueError(f"required check {check['id']} failed without per-test evidence")
    if not failures:
        raise ValueError("the attempt has no assertion failure to waive")
    return failures


def _load_report(directory, report_sha256, job_id):
    content = _read_regular(directory / "gate-report.json", ConfigurationError)
    _expect(_sha256(content) == report_sha256, job_id, "report hash")
    return _parse_json(content, ConfigurationError, "report")


def _validate_exception_event(job_dir, events, event, job):
    job_id = job.job_id
    approvals = [item for item in events if item["type"] == "EXCEPTION_APPROVED"]
    if event["type"] == "EXCEPTION_INVALIDATED":
        approval = next(
            (item for item in approvals if item["approval_id"] == event["approval_id"]), None
        )
        observed_id = event["observed_attempt_id"]
        observed = next(
            (
                item
                for item in events
                if item["type"] == "BASELINE_COMPLETED" and item["attempt_id"] == observed_id
            ),
            None,
        )
        _expect(
            approval is not None
            and observed is not None
            and observed_id != approval["attempt_id"]
            and events.index(observed) > events.index(approval)
            and event["test_id"] == approval["test_id"]
            and event["observed_report_sha256"] == observed["report_sha256"]
            and all(
                item["type"] != "EXCEPTION_INVALIDATED"
                or item["approval_id"] != event["approval_id"]
                for item in events
            ),
            job_id,
            "exception invalidation",
        )
        report = _load_report(
            _attempt_dir(job_dir, observed_id, job_id), observed["report_sha256"], job_id
        )
        results = [test for test in report["tests"] if test["id"] == event["test_id"]]
        _expect(
            report["diagnostics"] == []
            and len(results) == 1
            and results[0]["outcome"] == "PASS",
            job_id,
            "observed pass",
        )
        return

    attempt_id = event["attempt_id"]
    directory = _attempt_dir(job_dir, attempt_id, job_id)
    starts = [item for item in events if item["type"] == "BASELINE_STARTED"]
    completed = next(
        (
            item
            for item in events
            if item["type"] == "BASELINE_COMPLETED" and item["attempt_id"] == attempt_id
        ),
        None,
    )
    fingerprint = event["fingerprint"]
    _expect(
        starts
        and starts[-1]["attempt_id"] == attempt_id
        and completed is not None
        and completed["verdict"] == "FAIL"
        and all(
            item["type"] != "BASELINE_ACCEPTED" or item["attempt_id"] != attempt_id
            for item in events
        )
        and isinstance(event["approval_id"], str)
        and str(_uuid(event["approval_id"])) == event["approval_id"]
        and all(item["approval_id"] != event["approval_id"] for item in approvals)
        and all(
            item["attempt_id"] != attempt_id or item["test_id"] != event["test_id"]
            for item in approvals
        )
        and event["report_sha256"] == completed["report_sha256"]
        and event["candidate_sha"] == completed["candidate_sha"]
        and event["environment_sha256"] == starts[-1]["environment_sha256"]
        and isinstance(event["actor"], str)
        and event["actor"].strip() != ""
        and isinstance(event["reason"], str)
        and event["reason"].strip() != ""
        and isinstance(fingerprint, dict)
        and set(fingerprint) == FINGERPRINT_KEYS,
        job_id,
        "exception approval",
    )
    try:
        failures = _waivable_failures(_load_report(directory, completed["report_sha256"], job_id))
    except (ValueError, KeyError, TypeError) as error:
        raise ConfigurationError(f"invalid baseline exception for job {job_id}: {error}") from error
    matching = [test for test in failures if test["id"] == event["test_id"]]
    _expect(
        len(matching) == 1
        and event["category"] == matching[0]["failure"]["category"]
        and fingerprint == _fingerprint(matching[0]["failure"]["evidence"], job.worktree_path),
        job_id,
        "exception evidence",
    )


def validate_baseline_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    kind = event["type"]
    _expect(
        workflow_version == 2
        and event_job == job
        and job.state in {"DRAFT_SPEC", "SPEC_APPROVED"}
        and job.worktree_status == "attached"
        and set(event) == EVENT_KEYS | EVENT_FIELDS[kind],
        job_id,
        f"{kind} event",
    )
    if kind in {"EXCEPTION_APPROVED", "EXCEPTION_INVALIDATED"}:
        _validate_exception_event(job_dir, events, event, job)
        return
    attempt_id = event["attempt_id"]
    directory = _attempt_dir(job_dir, attempt_id, job_id)
    starts = [item for item in events if item["type"] == "BASELINE_STARTED"]
    completions = {
        item["attempt_id"]: item for item in events if item["type"] == "BASELINE_COMPLETED"
    }
    _expect(COMMIT_SHA.fullmatch(str(event["candidate_sha"])), job_id, "candidate SHA")

    if kind == "BASELINE_STARTED":
        _expect(
            all(item["attempt_id"] != attempt_id for item in starts)
            and all(
                isinstance(event[field], str) and SHA256.fullmatch(event[field])
                for field in (
                    "adapter_revision_id",
                    "adapter_sha256",
                    "config_sha256",
                    "environment_sha256",
                    "request_sha256",
                )
            ),
            job_id,
            "start event",
        )
        request = _canonical_artifact(directory / "request.json", job_id, "request")
        _expect(
            set(request) == REQUEST_KEYS
            and request["schema_version"] == 2
            and type(request["schema_version"]) is int
            and request["job_id"] == job_id
            and request["attempt_id"] == attempt_id
            and request["mode"] == "full"
            and request["head_sha"] == event["candidate_sha"]
            and request["adapter_sha256"] == event["adapter_sha256"]
            and request["selected_ids"] == []
            and request["excluded_ids"] == []
            and request["manifest_path"] is None
            and request["manifest_sha256"] is None
            and request["request_sha256"] == event["request_sha256"] == _request_hash(request),
            job_id,
            "request",
        )
        environment = _canonical_artifact(directory / "environment.json", job_id, "environment")
        _expect(
            _sha256(_canonical(environment)) == event["environment_sha256"]
            and environment.get("adapter_sha256") == event["adapter_sha256"]
            and environment.get("config_sha256") == event["config_sha256"],
            job_id,
            "environment identity",
        )
        return

    _expect(
        starts and starts[-1]["attempt_id"] == attempt_id, job_id, "attempt order"
    )
    started = starts[-1]
    if kind == "BASELINE_COMPLETED":
        _expect(
            attempt_id not in completions
            and event["verdict"] in {"PASS", "FAIL"}
            and event["candidate_sha"] == started["candidate_sha"]
            and event["report_path"] == f"gate/{attempt_id}/gate-report.json"
            and isinstance(event["report_sha256"], str)
            and SHA256.fullmatch(event["report_sha256"]),
            job_id,
            "completion event",
        )
        content = _read_regular(directory / "gate-report.json", ConfigurationError)
        _expect(_sha256(content) == event["report_sha256"], job_id, "report hash")
        report = _parse_json(content, ConfigurationError, "report")
        _validate_gate_report(directory, report, started, event, job_id)
        return

    completed = completions.get(attempt_id)
    _expect(
        completed is not None
        and all(item["type"] != "BASELINE_ACCEPTED" or item["attempt_id"] != attempt_id
                for item in events)
        and event["report_sha256"] == completed["report_sha256"]
        and event["candidate_sha"] == completed["candidate_sha"]
        and event["disposition"] in {"PASS", "PASS_WITH_EXCEPTION"}
        and completed["verdict"] == ("PASS" if event["disposition"] == "PASS" else "FAIL"),
        job_id,
        "acceptance event",
    )
    approvals = [
        item
        for item in events
        if item["type"] == "EXCEPTION_APPROVED" and item["attempt_id"] == attempt_id
    ]
    if event["disposition"] == "PASS":
        _expect(event["approval_ids"] == [] and not approvals, job_id, "acceptance event")
        return
    try:
        failures = _waivable_failures(_load_report(directory, event["report_sha256"], job_id))
    except (ValueError, KeyError, TypeError) as error:
        raise ConfigurationError(f"invalid baseline acceptance for job {job_id}: {error}") from error
    _expect(
        sorted(item["test_id"] for item in approvals) == sorted(test["id"] for test in failures)
        and event["approval_ids"] == [item["approval_id"] for item in approvals],
        job_id,
        "exception coverage",
    )


def _validate_gate_report(directory, report, started, event, job_id):
    _expect(isinstance(report, dict) and set(report) == GATE_REPORT_KEYS, job_id, "report fields")
    inputs = report["inputs"]
    _expect(
        report["schema_version"] == 2
        and report["gate_type"] == "initial_baseline"
        and report["job_id"] == job_id
        and report["attempt_id"] == event["attempt_id"]
        and report["candidate_sha"] == event["candidate_sha"]
        and report["verdict"] == event["verdict"]
        and isinstance(inputs, dict)
        and inputs.get("adapter_sha256") == started["adapter_sha256"]
        and inputs.get("environment_sha256") == started["environment_sha256"]
        and inputs.get("request_sha256") == started["request_sha256"]
        and isinstance(report["diagnostics"], list)
        and isinstance(report["checks"], list)
        and isinstance(report["tests"], list)
        and report["logs"] == {"stdout": "checks.stdout.txt", "stderr": "checks.stderr.txt"}
        and isinstance(report["log_sha256"], dict),
        job_id,
        "report",
    )
    for stream, name in report["logs"].items():
        content = _read_regular(directory / name, ConfigurationError)
        _expect(report["log_sha256"].get(stream) == _sha256(content), job_id, "log hash")
    if report["verdict"] == "PASS":
        try:
            passed = (
                not report["diagnostics"]
                and report["head_sha"] == report["candidate_sha"]
                and report["discovery"]["complete"] is True
                and report["discovery"]["test_count"] == len(report["tests"])
                and all(
                    check["status"] == "PASS" for check in report["checks"] if check["required"]
                )
                and all(test["outcome"] == "PASS" for test in report["tests"])
            )
        except (KeyError, TypeError):
            passed = False
        _expect(passed, job_id, "passing report")


def _prepare_attempt(factory_root, job_id, current, *, require_clean=True):
    job = JobRecord.model_validate(current["job"])
    if current.get("workflow_version") != 2:
        raise FactoryError("initial baseline requires workflow version 2")
    if job.state not in {"DRAFT_SPEC", "SPEC_APPROVED"}:
        raise FactoryError("initial baseline requires DRAFT_SPEC or SPEC_APPROVED")
    if job.worktree_status != "attached" or not job.work_branch or not job.worktree_path:
        raise FactoryError("initial baseline requires an attached worktree")
    project_root, _ = _validate_job_project(job)
    worktree = _worktree_path(factory_root, job)
    if Path(job.worktree_path).resolve() != worktree.resolve() or worktree.is_symlink():
        raise ConfigurationError("registered worktree path has changed")
    _validate_registered_worktree(
        project_root, worktree, job.work_branch, _worktree_entries(project_root)
    )
    adapter = load_approved_adapter(factory_root, project_root)
    config = _load_model(factory_root / "config.json", FactoryConfig)
    secret_names = _validate_secret_env_vars(config)
    environment = capture_environment(adapter, worktree, secret_names)
    head = _git_head(worktree)
    if require_clean and _git_status(worktree):
        raise FactoryError("initial baseline requires a clean worktree")
    return project_root, worktree, adapter, secret_names, environment, head


def run_baseline(factory_root, job_id, automatic=False):
    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = factory_root.resolve()
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        try:
            project_root, worktree, adapter, secret_names, environment, head = (
                _prepare_attempt(factory_root, job_id, current)
            )
        except (ConfigurationError, FactoryError) as error:
            if not automatic:
                raise
            return {**current, "baseline": {"status": "NOT_STARTED", "reason": str(error)}}

        attempt_id = str(uuid4())
        gates = job_dir / "gate"
        if gates.is_symlink():
            raise ConfigurationError(f"invalid gate directory: {gates}")
        gates.mkdir(exist_ok=True)
        directory = gates / attempt_id
        directory.mkdir()
        request = {
            "schema_version": 2,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "mode": "full",
            "head_sha": head,
            "adapter_sha256": adapter.adapter_sha256,
            "selected_ids": [],
            "excluded_ids": [],
            "manifest_path": None,
            "manifest_sha256": None,
        }
        request["request_sha256"] = _request_hash(request)
        request_path = directory.resolve() / "request.json"
        environment_sha256 = _sha256(_canonical(environment))
        _write_new(request_path, _canonical(request))
        _write_new(directory / "environment.json", _canonical(environment))
        started_at = _timestamp()
        clock = time.monotonic()
        current = _record_job_event(
            job_dir,
            current,
            "BASELINE_STARTED",
            "Initial baseline attempt started",
            {
                "attempt_id": attempt_id,
                "candidate_sha": head,
                "adapter_revision_id": adapter.revision_id,
                "adapter_sha256": adapter.adapter_sha256,
                "config_sha256": adapter.config_sha256,
                "environment_sha256": environment_sha256,
                "request_sha256": request["request_sha256"],
            },
        )

        diagnostics = []
        run = None
        try:
            run = run_approved_adapter(
                factory_root,
                project_root,
                ["--mode", "full", "--request", str(request_path)],
                worktree,
                adapter.revision_id,
            )
        except (ConfigurationError, FactoryError, OSError) as error:
            diagnostics.append(f"adapter could not run: {error}")
        stdout = run.stdout if run else b""
        stderr = run.stderr if run else b""
        _write_new(directory / "checks.stdout.txt", stdout)
        _write_new(directory / "checks.stderr.txt", stderr)

        adapter_report = None
        if run is not None:
            if run.error:
                diagnostics.append(f"adapter failed: {run.error}")
            elif run.exit_code != 0:
                diagnostics.append(f"adapter exited with code {run.exit_code}")
            else:
                try:
                    adapter_report = _validate_adapter_report(stdout, request, adapter.config)
                except ValueError as error:
                    diagnostics.append(f"invalid adapter report: {error}")

        try:
            after_head = _git_head(worktree)
            if after_head != head:
                diagnostics.append(f"HEAD changed during the attempt: {head} -> {after_head}")
            if _git_status(worktree):
                diagnostics.append("worktree changed during the attempt")
        except FactoryError as error:
            after_head = head
            diagnostics.append(f"cannot verify the worktree after the attempt: {error}")
        try:
            if _read_regular(request_path) != _canonical(request):
                diagnostics.append("request changed during the attempt")
        except FactoryError as error:
            diagnostics.append(f"request changed during the attempt: {error}")
        try:
            after_environment = capture_environment(adapter, worktree, secret_names)
            if _sha256(_canonical(after_environment)) != environment_sha256:
                diagnostics.append("environment identity changed during the attempt")
        except FactoryError as error:
            diagnostics.append(f"cannot verify the environment after the attempt: {error}")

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
                    "runner_completed": check["exit_code"]
                    in configured[check["id"]].completed_exit_codes,
                }
                for check in adapter_report["checks"]
            ]
            tests = adapter_report["tests"]
        passed = (
            adapter_report is not None
            and not diagnostics
            and all(check["status"] == "PASS" for check in checks if check["required"])
            and all(test["outcome"] == "PASS" for test in tests)
        )
        verdict = "PASS" if passed else "FAIL"
        report = {
            "schema_version": 2,
            "gate_type": "initial_baseline",
            "job_id": job_id,
            "attempt_id": attempt_id,
            "feature_ids": [],
            "slice_id": None,
            "candidate_sha": head,
            "job_base_sha": None,
            "gate_base_sha": None,
            "comparison_base_sha": head,
            "head_sha": after_head,
            "started_at": started_at,
            "completed_at": _timestamp(),
            "duration_ms": int((time.monotonic() - clock) * 1000),
            "inputs": {
                "spec_sha256": None,
                "tests_sha256": None,
                "slice_plan_sha256": None,
                "scope_sha256": None,
                "adapter_sha256": adapter.adapter_sha256,
                "environment_sha256": environment_sha256,
                "request_sha256": request["request_sha256"],
            },
            "checks": checks,
            "tests": tests,
            "acceptance_criteria": [],
            "exceptions": [],
            "baseline_comparison": None,
            "scope": {"changed_paths": [], "violations": []},
            "protected_paths": {"violations": []},
            "logs": {"stdout": "checks.stdout.txt", "stderr": "checks.stderr.txt"},
            "log_sha256": {"stdout": _sha256(stdout), "stderr": _sha256(stderr)},
            "risk": {"status": "DEFERRED"},
            "discovery": {
                "complete": adapter_report is not None,
                "test_count": len(tests),
            },
            "diagnostics": diagnostics,
            "adapter": {
                "revision_id": adapter.revision_id,
                "exit_code": run.exit_code if run else None,
            },
            "verdict": verdict,
        }
        report_bytes = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
        report_sha256 = _sha256(report_bytes)
        _write_new(directory / "gate-report.json", report_bytes)
        report_path = f"gate/{attempt_id}/gate-report.json"
        current = _record_job_event(
            job_dir,
            current,
            "BASELINE_COMPLETED",
            f"Initial baseline attempt completed: {verdict}",
            {
                "attempt_id": attempt_id,
                "candidate_sha": head,
                "report_path": report_path,
                "report_sha256": report_sha256,
                "verdict": verdict,
            },
        )
        if not diagnostics:
            _, events = _read_event_log(job_dir / "events.jsonl", job_id)
            invalidated = {
                item["approval_id"] for item in events if item["type"] == "EXCEPTION_INVALIDATED"
            }
            passing = {test["id"] for test in tests if test["outcome"] == "PASS"}
            for approval in [item for item in events if item["type"] == "EXCEPTION_APPROVED"]:
                if approval["approval_id"] not in invalidated and approval["test_id"] in passing:
                    current = _record_job_event(
                        job_dir,
                        current,
                        "EXCEPTION_INVALIDATED",
                        "Exception invalidated by an observed PASS",
                        {
                            "approval_id": approval["approval_id"],
                            "observed_attempt_id": attempt_id,
                            "observed_report_sha256": report_sha256,
                            "test_id": approval["test_id"],
                        },
                    )
        if passed:
            current = _record_job_event(
                job_dir,
                current,
                "BASELINE_ACCEPTED",
                "Initial baseline accepted",
                {
                    "attempt_id": attempt_id,
                    "report_sha256": report_sha256,
                    "candidate_sha": head,
                    "disposition": "PASS",
                    "approval_ids": [],
                },
            )
        return {
            **current,
            "baseline": {
                "status": "COMPLETED",
                "attempt_id": attempt_id,
                "verdict": verdict,
                "accepted": passed,
                "candidate_sha": head,
                "report_path": report_path,
                "report_sha256": report_sha256,
                "discovered_test_count": len(tests),
                "diagnostics": diagnostics,
            },
        }


def approve_exception(factory_root, job_id, attempt_id, test_id, reason, approved):
    if not approved:
        raise ConfigurationError("exception approval requires explicit --approve")
    reason = reason.strip()
    actor = getpass.getuser().strip()
    if not reason or not actor:
        raise ConfigurationError("exception approval requires a local actor and a reason")
    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = factory_root.resolve()
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        _, _, adapter, _, environment, head = _prepare_attempt(factory_root, job_id, current)
        job, events = _read_event_log(job_dir / "events.jsonl", job_id)
        starts = [item for item in events if item["type"] == "BASELINE_STARTED"]
        started = starts[-1] if starts else None
        if started is None or started["attempt_id"] != attempt_id:
            raise FactoryError("exception must reference the latest baseline attempt")
        completed = next(
            (
                item
                for item in events
                if item["type"] == "BASELINE_COMPLETED" and item["attempt_id"] == attempt_id
            ),
            None,
        )
        if completed is None or completed["verdict"] != "FAIL":
            raise FactoryError("exception requires a completed failed baseline attempt")
        if any(
            item["type"] == "BASELINE_ACCEPTED" and item["attempt_id"] == attempt_id
            for item in events
        ):
            raise FactoryError("baseline attempt is already accepted")
        if (
            head != started["candidate_sha"]
            or adapter.revision_id != started["adapter_revision_id"]
            or _sha256(_canonical(environment)) != started["environment_sha256"]
        ):
            raise FactoryError("HEAD, adapter or environment changed since the baseline attempt")
        directory = _attempt_dir(job_dir, attempt_id, job_id)
        try:
            failures = _waivable_failures(
                _load_report(directory, completed["report_sha256"], job_id)
            )
        except (ValueError, KeyError, TypeError) as error:
            raise FactoryError(f"baseline attempt is not eligible for exceptions: {error}") from error
        matching = [test for test in failures if test["id"] == test_id]
        if len(matching) != 1:
            raise FactoryError("test is not an executed assertion failure of the attempt")
        approvals = [
            item
            for item in events
            if item["type"] == "EXCEPTION_APPROVED" and item["attempt_id"] == attempt_id
        ]
        if any(item["test_id"] == test_id for item in approvals):
            raise FactoryError("test already has an exception for this attempt")

        approval_id = str(uuid4())
        current = _record_job_event(
            job_dir,
            current,
            "EXCEPTION_APPROVED",
            reason,
            {
                "approval_id": approval_id,
                "attempt_id": attempt_id,
                "report_sha256": completed["report_sha256"],
                "candidate_sha": started["candidate_sha"],
                "environment_sha256": started["environment_sha256"],
                "test_id": test_id,
                "category": matching[0]["failure"]["category"],
                "fingerprint": _fingerprint(matching[0]["failure"]["evidence"], job.worktree_path),
            },
        )
        approval_ids = [item["approval_id"] for item in approvals] + [approval_id]
        pending = sorted(
            {test["id"] for test in failures}
            - {item["test_id"] for item in approvals}
            - {test_id}
        )
        if not pending:
            current = _record_job_event(
                job_dir,
                current,
                "BASELINE_ACCEPTED",
                "Initial baseline accepted with exceptions",
                {
                    "attempt_id": attempt_id,
                    "report_sha256": completed["report_sha256"],
                    "candidate_sha": started["candidate_sha"],
                    "disposition": "PASS_WITH_EXCEPTION",
                    "approval_ids": approval_ids,
                },
            )
        return {
            **current,
            "exception": {
                "approval_id": approval_id,
                "attempt_id": attempt_id,
                "test_id": test_id,
                "accepted": not pending,
                "disposition": "PASS_WITH_EXCEPTION" if not pending else None,
                "approval_ids": approval_ids,
                "pending_test_ids": pending,
            },
        }
