import getpass
import json
import os
import re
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
from .baseline import (
    ADAPTER_REPORT_KEYS,
    COMMIT_SHA,
    EVENT_KEYS,
    GATE_REPORT_KEYS,
    _check_checks_and_tests,
    _fingerprint,
    _git_head,
    _git_status,
    _request_hash,
    _timestamp,
    _unique_ids,
    _uuid,
    _validate_adapter_report,
    capture_environment,
)
from .g0 import _g0_status, _last_baseline, _read_input, parse_scope
from .gate import (
    GateResult,
    _matches_path,
    _validate_base_sha,
    _validate_secret_env_vars,
    assess_changes,
)
from .job import (
    ConfigurationError,
    FactoryConfig,
    FactoryError,
    GateAttemptsExhausted,
    JobRecord,
    _job_location,
    _job_lock,
    _load_model,
    _run_git,
    _read_event_log,
    _read_job_contents,
    _reject_json_constant,
    _strict_json_object,
)
from .red import (
    _append_event,
    _latest_g1,
    _reject_job_paths,
    _worktree,
    require_verified_checkpoint,
)

PLAN_FIELDS = {
    "checkpoint_id",
    "g1_seq",
    "g0_id",
    "plan_path",
    "plan_sha256",
    "init_script_path",
    "init_script_sha256",
    "scope_sha256",
    "spec_sha256",
    "tests_sha256",
    "setup_commit",
}
PLAN_START_FIELDS = (PLAN_FIELDS - {"setup_commit"}) | {"setup_parent_sha"}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
FAILED = {"ASSERTION_FAILURE", "ERROR"}
PASSING = {"PASS", "PASS_WITH_EXCEPTION"}
RECORD_FIELDS = {
    "attempt_id",
    "gate_type",
    "slice_id",
    "plan_seq",
    "report_path",
    "report_sha256",
    "gate_base_sha",
    "comparison_base_sha",
    "head_sha",
    "verdict",
    "approval_ids",
}
RECORD_TYPES = {"SLICE_GATE_RECORDED", "FINAL_GATE_RECORDED"}
MAX_ATTEMPTS = 3
START_FIELDS = {"attempt_id", "gate_type", "slice_id", "plan_seq", "comparison_base_sha"}
REVIEW_FIELDS = {"gate_type", "slice_id", "plan_seq", "batch", "attempt_ids"}


def _load_json(content, label):
    try:
        return json.loads(
            content.decode("utf-8"),
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError) as error:
        raise ConfigurationError(f"invalid {label}: {error}") from error


def _plan_bytes(plan):
    return (json.dumps(plan, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _shape(value, keys, label):
    if not isinstance(value, dict) or set(value) != keys:
        raise ConfigurationError(f"{label} must contain exactly: {', '.join(sorted(keys))}")
    return value


def _names(value, label):
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, str) and ID.fullmatch(item) for item in value)
        or len(set(value)) != len(value)
    ):
        raise ConfigurationError(f"{label} must be a non-empty list of unique IDs")
    return value


def _safe_path(path, allowed):
    parts = path.split("/") if isinstance(path, str) else [""]
    if (
        not isinstance(path, str)
        or any(character in path for character in "\\*?[]\0\r\n")
        or path.startswith("/")
        or (len(path) > 1 and path[1] == ":")
        or any(part in {"", ".", ".."} for part in parts)
        or path == ".factory/init.py"
    ):
        raise ConfigurationError(f"unsafe slice path: {path!r}")
    if not any(_matches_path(pattern, path) for pattern in allowed):
        raise ConfigurationError(f"slice path is outside the approved scope: {path}")


def validate_plan(plan, features, tests, allowed):
    """Validate a v2 slice plan against G0 features, G1 tests (id -> ACs) and the scope."""
    _shape(plan, {"schema_version", "features"}, "slice plan")
    if type(plan["schema_version"]) is not int or plan["schema_version"] != 2:
        raise ConfigurationError("slice plan schema_version must be 2")
    expected = {item["id"]: set(item["acceptance_criteria"]) for item in features}
    if not isinstance(plan["features"], list) or sorted(
        item.get("id") if isinstance(item, dict) else None for item in plan["features"]
    ) != sorted(expected):
        raise ConfigurationError("the plan must contain exactly the approved features")
    owner = {}
    slice_ids = set()
    for feature in plan["features"]:
        _shape(feature, {"id", "title", "acceptance_criteria", "slices"}, "plan feature")
        criteria = set(_names(feature["acceptance_criteria"], "feature acceptance_criteria"))
        if criteria != expected[feature["id"]] or not (
            isinstance(feature["title"], str) and feature["title"].strip()
        ):
            raise ConfigurationError(f"feature {feature['id']} differs from the approved spec")
        if not isinstance(feature["slices"], list) or not feature["slices"]:
            raise ConfigurationError(f"feature {feature['id']} needs at least one slice")
        covered = set()
        proven = set()
        for item in feature["slices"]:
            _shape(
                item,
                {"id", "goal", "paths", "acceptance_criteria", "test_ids"},
                "plan slice",
            )
            if (
                not isinstance(item["id"], str)
                or not ID.fullmatch(item["id"])
                or item["id"] in slice_ids
                or not (isinstance(item["goal"], str) and item["goal"].strip())
            ):
                raise ConfigurationError(f"invalid or duplicate slice: {item['id']!r}")
            slice_ids.add(item["id"])
            paths = item["paths"]
            if not isinstance(paths, list) or not paths or len(set(paths)) != len(paths):
                raise ConfigurationError(f"slice {item['id']} needs unique paths")
            for path in paths:
                _safe_path(path, allowed)
            slice_criteria = set(_names(item["acceptance_criteria"], "slice acceptance_criteria"))
            if not slice_criteria <= criteria:
                raise ConfigurationError(f"slice {item['id']} uses criteria of another feature")
            for test_id in _unique_list(item["test_ids"], "slice test_ids"):
                if test_id not in tests or test_id in owner:
                    raise ConfigurationError(
                        f"test {test_id} is unregistered or assigned to more than one slice"
                    )
                if not tests[test_id] or not tests[test_id] <= slice_criteria:
                    raise ConfigurationError(
                        f"test {test_id} covers criteria outside slice {item['id']}"
                    )
                owner[test_id] = item["id"]
                proven |= tests[test_id]
            covered |= slice_criteria
        if covered != criteria or proven != criteria:
            raise ConfigurationError(
                f"feature {feature['id']} has criteria without a slice or without a test"
            )
    if set(owner) != set(tests):
        raise ConfigurationError("every registered test must belong to exactly one slice")


def _unique_list(value, label):
    try:
        ids = _unique_ids(value, label)
    except ValueError as error:
        raise ConfigurationError(str(error)) from error
    if not ids:
        raise ConfigurationError(f"{label} must not be empty")
    return ids


def _inputs(job_dir, events):
    g0, valid = _g0_status(events)
    g1 = _latest_g1(events)
    if g0 is None or not valid or g0["g0_id"] != g1["g0_id"]:
        raise FactoryError("G0 is missing or invalidated by a later baseline attempt")
    manifest = _read_regular(job_dir / g1["manifest_path"], ConfigurationError)
    scope_bytes = _read_regular(job_dir / g0["scope_path"], ConfigurationError)
    if _sha256(manifest) != g1["manifest_sha256"] or _sha256(scope_bytes) != g0["scope_sha256"]:
        raise ConfigurationError("approved tests or scope changed")
    tests = {
        item["id"]: set(item["acceptance_criteria"]) for item in json.loads(manifest)["tests"]
    }
    return g0, g1, tests, parse_scope(scope_bytes)


def approve_plan(factory_root, job_id, plan_path, init_script_path):
    plan_content = _read_input(plan_path, "slice plan")
    script_content = _read_input(init_script_path, "initializer script")
    plan = _load_json(plan_content, "slice plan")
    try:
        compile(script_content.decode("utf-8"), ".factory/init.py", "exec")
    except (SyntaxError, ValueError) as error:
        raise ConfigurationError(f"initializer script is invalid Python: {error}") from error

    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        job = JobRecord.model_validate(current["job"])
        _, events = _read_event_log(job_dir / "events.jsonl", job_id)
        if job.state != "TESTS_RED_OK":
            raise ConfigurationError("slice plan approval requires TESTS_RED_OK")
        checkpoint = require_verified_checkpoint(factory_root, job_dir, current, events)
        if any(
            item["type"] == "PLAN_APPROVED" and item["seq"] > checkpoint["seq"]
            for item in events
        ):
            raise FactoryError("a slice plan is already approved for this checkpoint")
        g0, g1, tests, scope = _inputs(job_dir, events)
        validate_plan(plan, g0["features"], tests, scope["allowed_paths"])
        stored = _plan_bytes(plan)

        if current["last_event"]["type"] == "PLAN_APPROVAL_STARTED":
            start = current["last_event"]
            if (
                _sha256(stored) != start["plan_sha256"]
                or _sha256(script_content) != start["init_script_sha256"]
            ):
                raise ConfigurationError(
                    "plan recovery inputs do not match the recorded approval intent"
                )
            details = {
                key: start[key]
                for key in PLAN_FIELDS - {"setup_commit"}
            }
            if start["setup_parent_sha"] != checkpoint["gate_base_sha"]:
                raise ConfigurationError("plan setup parent no longer matches the checkpoint")
        else:
            if current["last_event"]["type"] not in {
                "CHECKPOINT_COMPLETED",
                "INITIALIZER_RUN_COMPLETED",
                "JOB_RESUMED",
            }:
                raise ConfigurationError(
                    "slice plan approval cannot start from the current journal event"
                )
            plan_id = str(uuid4())
            root = _reject_job_paths(job_dir, "plan")
            root.mkdir(exist_ok=True)
            directory = root / plan_id
            directory.mkdir()
            _write_new(directory / "slice-plan.json", stored)
            _write_new(directory / "init.py", script_content)
            details = {
                "checkpoint_id": checkpoint["checkpoint_id"],
                "g1_seq": g1["seq"],
                "g0_id": g0["g0_id"],
                "plan_path": f"plan/{plan_id}/slice-plan.json",
                "plan_sha256": _sha256(stored),
                "init_script_path": f"plan/{plan_id}/init.py",
                "init_script_sha256": _sha256(script_content),
                "scope_sha256": g0["scope_sha256"],
                "spec_sha256": g0["spec_sha256"],
                "tests_sha256": g1["manifest_sha256"],
            }
            _, worktree = _worktree(factory_root, job)
            if (
                worktree.is_symlink()
                or not worktree.is_dir()
                or _git_head(worktree) != checkpoint["gate_base_sha"]
                or _run_git(
                    worktree,
                    ["status", "--porcelain", "--untracked-files=all", "--ignored"],
                    "check plan approval worktree",
                )
            ):
                raise FactoryError(
                    "plan approval requires a clean worktree at the verified checkpoint"
                )
            start_details = {
                **details,
                "setup_parent_sha": checkpoint["gate_base_sha"],
            }
            current = _append_event(
                job_dir,
                current,
                job.model_copy(update={"updated_at": _timestamp()}),
                "PLAN_APPROVAL_STARTED",
                "Approved initializer setup commit started",
                start_details,
            )
            start = current["last_event"]

        _, worktree = _worktree(factory_root, job)
        setup_commit = _commit_initializer_setup(
            worktree,
            start["setup_parent_sha"],
            job_dir / start["init_script_path"],
            script_content,
        )
        details["setup_commit"] = setup_commit
        updated = job.model_copy(update={"state": "BUILDING", "updated_at": _timestamp()})
        persisted = _append_event(
            job_dir, current, updated, "PLAN_APPROVED", "Slice plan approved", details
        )
        return {**persisted, "plan": details}


def _commit_initializer_setup(worktree, parent_sha, script_path, script_content):
    target = worktree / ".factory" / "init.py"
    if (
        (worktree / ".factory").is_symlink()
        or not (worktree / ".factory").is_dir()
        or target.is_symlink()
    ):
        raise ConfigurationError("initializer setup target is missing or invalid")
    head = _git_head(worktree)
    if head == parent_sha:
        status = _run_git(
            worktree,
            ["status", "--porcelain", "--untracked-files=all", "--ignored"],
            "check initializer setup worktree",
        )
        if status:
            lines = status.splitlines()
            if (
                len(lines) != 1
                or lines[0][3:] != ".factory/init.py"
                or not target.is_file()
                or _sha256(target.read_bytes()) != _sha256(script_content)
            ):
                raise FactoryError("initializer setup recovery found unexpected worktree changes")
        elif target.exists():
            raise FactoryError("initializer setup target exists without a journaled change")
        if not target.exists():
            with target.open("xb") as stream:
                stream.write(script_content)
                stream.flush()
                os.fsync(stream.fileno())
        if _sha256(target.read_bytes()) != _sha256(script_content):
            raise FactoryError("initializer setup target differs from the approved script")
        _run_git(worktree, ["add", "--", ".factory/init.py"], "stage initializer setup")
        _run_git(
            worktree,
            [
                "commit",
                "--only",
                "-m",
                "Add approved initializer setup",
                "--",
                ".factory/init.py",
            ],
            "commit initializer setup",
        )
        head = _git_head(worktree)
    elif not target.is_file() or _sha256(target.read_bytes()) != _sha256(script_content):
        raise FactoryError("initializer setup recovery cannot verify its target")

    _verify_initializer_setup_commit(worktree, parent_sha, head, script_content)
    if _run_git(
        worktree,
        ["status", "--porcelain", "--untracked-files=all", "--ignored"],
        "verify clean initializer setup worktree",
    ):
        raise FactoryError("initializer setup commit did not leave a clean worktree")
    return head


def _verify_initializer_setup_commit(worktree, parent_sha, setup_commit, script_content):
    parent_line = _run_git(
        worktree,
        ["rev-list", "--parents", "-n", "1", setup_commit],
        "verify setup commit parent",
    ).split()
    changed = _run_git(
        worktree,
        ["diff-tree", "--no-commit-id", "--name-only", "-r", setup_commit],
        "verify setup commit paths",
    ).splitlines()
    if (
        parent_line != [setup_commit, parent_sha]
        or changed != [".factory/init.py"]
        or _run_git(
            worktree,
            ["rev-list", "--count", f"{parent_sha}..{setup_commit}"],
            "verify setup commit count",
        )
        != "1"
    ):
        raise ConfigurationError(
            "initializer setup commit does not contain only its approved script"
        )
    stored = subprocess.run(
        ["git", "show", f"{setup_commit}:.factory/init.py"],
        cwd=worktree,
        capture_output=True,
        check=False,
    )
    if stored.returncode or stored.stdout != script_content:
        raise ConfigurationError(
            "initializer setup commit content differs from the approved script"
        )
    if not _ancestor(worktree, setup_commit, _git_head(worktree)):
        raise ConfigurationError("initializer setup commit is not on the job worktree")


def _check(condition, job_id, what):
    if not condition:
        raise ConfigurationError(f"invalid {what} for job {job_id}")


def _validate_plan_artifacts(job_dir, events, event, job_id, g0, g1):
    plan_path, script_path = event["plan_path"], event["init_script_path"]
    match = (
        re.fullmatch(r"plan/([0-9a-f-]{36})/slice-plan\.json", plan_path)
        if isinstance(plan_path, str)
        else None
    )
    _check(
        match is not None
        and str(_uuid(match[1])) == match[1]
        and script_path == f"plan/{match[1]}/init.py"
        and event["g1_seq"] == g1["seq"]
        and event["g0_id"] == g0["g0_id"]
        and event["scope_sha256"] == g0["scope_sha256"]
        and event["spec_sha256"] == g0["spec_sha256"]
        and event["tests_sha256"] == g1["manifest_sha256"],
        job_id,
        "plan binding",
    )
    _reject_job_paths(job_dir, "plan", match[1])
    stored = _read_regular(job_dir / plan_path, ConfigurationError)
    script = _read_regular(job_dir / script_path, ConfigurationError)
    _check(
        _sha256(stored) == event["plan_sha256"]
        and _sha256(script) == event["init_script_sha256"],
        job_id,
        "plan hash",
    )
    plan = _load_json(stored, "stored slice plan")
    _check(stored == _plan_bytes(plan), job_id, "plan encoding")
    _, _, tests, scope = _inputs(job_dir, events)
    validate_plan(plan, g0["features"], tests, scope["allowed_paths"])
    return script


def validate_plan_approval_started_event(
    job_dir, events, event, event_job, job, workflow_version
):
    job_id = job.job_id
    done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
    approvals = [item for item in events if item["type"] == "G1_APPROVED"]
    g0, valid = _g0_status(events)
    _check(
        workflow_version == 2
        and set(event) == EVENT_KEYS | PLAN_START_FIELDS
        and job.state == "TESTS_RED_OK"
        and job.worktree_status == "attached"
        and bool(done)
        and bool(approvals)
        and done[-1]["seq"] > approvals[-1]["seq"]
        and g0 is not None
        and valid
        and g0["g0_id"] == approvals[-1]["g0_id"]
        and event["setup_parent_sha"] == done[-1]["gate_base_sha"]
        and events[-1]["type"]
        in {"CHECKPOINT_COMPLETED", "INITIALIZER_RUN_COMPLETED", "JOB_RESUMED"}
        and not any(
            item["type"] in {"PLAN_APPROVAL_STARTED", "PLAN_APPROVED"}
            and item["seq"] > done[-1]["seq"]
            for item in events
        )
        and event_job
        == job.model_copy(update={"updated_at": event_job.updated_at}),
        job_id,
        "plan approval intent",
    )
    _check(
        event["checkpoint_id"] == done[-1]["checkpoint_id"],
        job_id,
        "plan checkpoint binding",
    )
    _validate_plan_artifacts(job_dir, events, event, job_id, g0, approvals[-1])


def validate_plan_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
    approvals = [item for item in events if item["type"] == "G1_APPROVED"]
    g0, valid = _g0_status(events)
    _check(
        workflow_version == 2
        and job.state == "TESTS_RED_OK"
        and job.worktree_status == "attached"
        and set(event) == EVENT_KEYS | PLAN_FIELDS
        and bool(done)
        and bool(approvals)
        and done[-1]["seq"] > approvals[-1]["seq"]
        and g0 is not None
        and valid
        and g0["g0_id"] == approvals[-1]["g0_id"]
        and events[-1]["type"] == "PLAN_APPROVAL_STARTED"
        and not any(
            item["type"] == "PLAN_APPROVED" and item["seq"] > done[-1]["seq"]
            for item in events
        )
        and event_job
        == job.model_copy(
            update={"state": "BUILDING", "resume_state": None, "updated_at": event_job.updated_at}
        ),
        job_id,
        "plan event",
    )
    start = events[-1]
    g1 = approvals[-1]
    _check(
        set(start) == EVENT_KEYS | PLAN_START_FIELDS
        and all(
            event[key] == start[key]
            for key in PLAN_FIELDS - {"setup_commit"}
        )
        and start["setup_parent_sha"] == done[-1]["gate_base_sha"]
        and event["checkpoint_id"] == done[-1]["checkpoint_id"]
        and isinstance(event["setup_commit"], str)
        and COMMIT_SHA.fullmatch(event["setup_commit"]) is not None
        and event["setup_commit"] != start["setup_parent_sha"],
        job_id,
        "plan approval completion",
    )
    script = _validate_plan_artifacts(job_dir, events, event, job_id, g0, g1)
    worktree = Path(job.worktree_path)
    if worktree.is_symlink() or not worktree.is_dir():
        raise ConfigurationError("plan setup worktree is missing or invalid")
    _verify_initializer_setup_commit(
        worktree, start["setup_parent_sha"], event["setup_commit"], script
    )


BUILDER_START_FIELDS = {
    "run_id",
    "feature_id",
    "slice_id",
    "profile",
    "head_before",
    "plan_seq",
    "plan_sha256",
    "init_script_sha256",
    "task_path",
    "task_sha256",
}
BUILDER_RESULT_FIELDS = {
    "run_id",
    "feature_id",
    "slice_id",
    "outcome",
    "run_dir",
    "session_id",
    "task_sha256",
    "recovered",
}


def validate_builder_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    started = event["type"] == "BUILDER_ATTEMPT_STARTED"
    expected_fields = (
        BUILDER_START_FIELDS
        if started
        else BUILDER_RESULT_FIELDS
        | (
            {"commit_sha", "test_ids", "handoff"}
            if event.get("outcome") == "OK"
            else {"failure_stage", "failure_reason"}
        )
    )
    _check(
        workflow_version == 2
        and event["type"]
        in {"BUILDER_ATTEMPT_STARTED", "BUILDER_ATTEMPT_COMPLETED"}
        and set(event) == EVENT_KEYS | expected_fields
        and event_job
        == job.model_copy(update={"updated_at": event_job.updated_at}),
        job_id,
        "Builder event",
    )
    plans = [item for item in events if item["type"] == "PLAN_APPROVED"]
    done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
    _check(
        bool(plans) and bool(done) and plans[-1]["seq"] > done[-1]["seq"],
        job_id,
        "Builder plan",
    )
    plan_event = plans[-1]
    plan_content = _read_regular(job_dir / plan_event["plan_path"], ConfigurationError)
    _check(_sha256(plan_content) == plan_event["plan_sha256"], job_id, "Builder plan hash")
    plan = _load_json(plan_content, "approved slice plan")
    ordered = [
        (feature, item)
        for feature in plan["features"]
        for item in feature["slices"]
    ]
    passed = _passed_slices(events, plan_event["seq"])
    _check(len(passed) < len(ordered), job_id, "Builder slice position")
    feature, item = ordered[len(passed)]
    plan_item_ok = (
        event.get("feature_id") == feature["id"]
        and event.get("slice_id") == item["id"]
    )

    if started:
        unfinished = any(
            prior["type"] == "BUILDER_ATTEMPT_STARTED"
            and not any(
                later["type"] == "BUILDER_ATTEMPT_COMPLETED"
                and later.get("run_id") == prior.get("run_id")
                for later in events[index + 1 :]
            )
            for index, prior in enumerate(events)
        )
        script = _read_regular(
            job_dir / plan_event["init_script_path"], ConfigurationError
        )
        task_path = event.get("task_path")
        task_hash = event.get("task_sha256")
        _check(
            job.state == "BUILDING"
            and events[-1]["type"]
            in {
                "PLAN_APPROVED",
                "SLICE_GATE_RECORDED",
                "BUILDER_ATTEMPT_COMPLETED",
                "JOB_RESUMED",
            }
            and not unfinished
            and plan_item_ok
            and event.get("plan_seq") == plan_event["seq"]
            and event.get("plan_sha256") == plan_event["plan_sha256"]
            and event.get("init_script_sha256") == _sha256(script)
            and isinstance(event.get("run_id"), str)
            and str(_uuid(event["run_id"])) == event["run_id"]
            and isinstance(event.get("profile"), str)
            and bool(event["profile"].strip())
            and isinstance(event.get("head_before"), str)
            and COMMIT_SHA.fullmatch(event["head_before"]) is not None
            and task_path == f"slice-runs/{event['run_id']}/task.md"
            and isinstance(task_hash, str)
            and SHA256.fullmatch(task_hash) is not None,
            job_id,
            "Builder start",
        )
        task = _read_regular(job_dir / task_path, ConfigurationError)
        _check(_sha256(task) == task_hash, job_id, "Builder task snapshot")
        return

    start = events[-1]
    _check(
        start["type"] == "BUILDER_ATTEMPT_STARTED"
        and job.state == "BUILDING"
        and event_job
        == job.model_copy(update={"updated_at": event_job.updated_at})
        and event.get("run_id") == start.get("run_id")
        and plan_item_ok
        and event.get("task_sha256") == start.get("task_sha256")
        and type(event.get("recovered")) is bool
        and event.get("outcome") in {"OK", "BUDGET", "TIMEOUT", "ERROR"},
        job_id,
        "Builder completion",
    )
    run_dir = event.get("run_dir")
    session_id = event.get("session_id")
    _check(
        (
            run_dir is None
            or (
                isinstance(run_dir, str)
                and re.fullmatch(r"runs/[1-9][0-9]*", run_dir) is not None
                and not (job_dir / run_dir).is_symlink()
                and (job_dir / run_dir).is_dir()
            )
        )
        and (
            session_id is None
            or (isinstance(session_id, str) and bool(session_id.strip()))
        ),
        job_id,
        "Builder diagnostic metadata",
    )
    if event["outcome"] == "OK":
        _check(
            isinstance(event.get("commit_sha"), str)
            and COMMIT_SHA.fullmatch(event["commit_sha"]) is not None
            and event.get("test_ids") == item["test_ids"]
            and isinstance(event.get("handoff"), str)
            and bool(event["handoff"].strip())
            and (
                event["recovered"]
                and run_dir is None
                and session_id is None
                or not event["recovered"]
                and run_dir is not None
            ),
            job_id,
            "successful Builder metadata",
        )
    else:
        _check(
            not event["recovered"]
            and event.get("failure_stage") in {"initializer_script", "runner"}
            and isinstance(event.get("failure_reason"), str)
            and bool(event["failure_reason"].strip()),
            job_id,
            "failed Builder metadata",
        )


def is_workflow_2(factory_root, job_id):
    try:
        _, job_dir = _job_location(factory_root, job_id)
        first = (job_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()[0]
        return json.loads(first).get("workflow_version") == 2
    except (ConfigurationError, FactoryError, OSError, ValueError, IndexError, AttributeError):
        return False


def _slice_report(stdout, request, config):
    try:
        return _check_slice_report(stdout, request, config)
    except (TypeError, KeyError, AttributeError) as error:
        raise ValueError(f"malformed report: {error!r}") from error


def _check_slice_report(stdout, request, config):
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
    if (
        report["selected_ids"] != request["selected_ids"]
        or report["excluded_ids"] != request["excluded_ids"]
    ):
        raise ValueError("report selection does not match the request")
    discovered = _unique_ids(report["discovered_ids"], "discovered_ids")
    return _check_checks_and_tests(report, config, discovered)


def _slice_proof(report, request, config):
    """Return diagnostics for missing proof that only the selected slice and fast regressions ran."""
    configured = {check.id: check for check in config.checks}
    fast = set(config.fast_regression_check_ids)
    selected, excluded = set(request["selected_ids"]), set(request["excluded_ids"])
    tests = {test["id"]: test for test in report["tests"]}
    diagnostics = []
    not_run = {"NOT_EXECUTED", "SKIPPED"}
    for test_id in sorted(selected):
        if test_id not in tests:
            diagnostics.append(f"selected test {test_id} was not discovered")
        elif tests[test_id]["outcome"] in not_run:
            diagnostics.append(f"selected test {test_id} was not executed")
    for test_id in sorted(excluded):
        if test_id in tests and tests[test_id]["outcome"] != "NOT_EXECUTED":
            diagnostics.append(f"excluded test {test_id} ran before its slice")
    applied = {
        check.id
        for check in config.checks
        if check.kind != "test"
        or check.id in fast
        or any(tests[item]["check_id"] == check.id for item in selected if item in tests)
    }
    for test_id in sorted(set(tests) - selected - excluded):
        test = tests[test_id]
        if test["check_id"] in fast:
            if test["outcome"] in not_run:
                diagnostics.append(f"regression test {test_id} was not executed")
        elif test["outcome"] != "NOT_EXECUTED":
            diagnostics.append(
                f"test {test_id} ran outside the selected slice and the fast regression checks"
            )
    for check in report["checks"]:
        if check["id"] not in applied:
            continue
        if check["status"] in not_run:
            diagnostics.append(f"check {check['id']} was not executed")
        elif check["exit_code"] not in configured[check["id"]].completed_exit_codes:
            diagnostics.append(f"check {check['id']} did not complete")
    return diagnostics


def _acceptance(features, tests, results):
    entries = []
    rank = ["FAIL", "MISSING_TEST", "SKIPPED", "NOT_EXECUTED", "PASS"]
    for feature in features:
        for criterion in feature["acceptance_criteria"]:
            ids = sorted(item for item, criteria in tests.items() if criterion in criteria)
            statuses = []
            for test_id in ids:
                test = results.get(test_id)
                if test is None:
                    statuses.append("MISSING_TEST")
                elif test["outcome"] in FAILED:
                    statuses.append("FAIL")
                else:
                    statuses.append(test["outcome"])
            status = min(statuses, key=rank.index) if statuses else "MISSING_TEST"
            entries.append(
                {"feature_id": feature["id"], "id": criterion, "status": status, "test_ids": ids}
            )
    return entries


def _active_exceptions(events, g0):
    approvals = {
        item["approval_id"]: item for item in events if item["type"] == "EXCEPTION_APPROVED"
    }
    try:
        return {approvals[item]["test_id"]: approvals[item] for item in g0["approval_ids"]}
    except KeyError as error:
        raise ConfigurationError("G0 references an unknown exception approval") from error


def _qualify(tests, active, registered, worktree_path):
    """Return the IDs of failures matching an exception and a predicate for check statuses."""
    covered = set()
    for test in tests:
        approval = active.get(test["id"])
        if (
            test["outcome"] == "ASSERTION_FAILURE"
            and approval is not None
            and test["id"] not in registered
            and test["failure"]["category"] == approval["category"]
            and _fingerprint(test["failure"]["evidence"], worktree_path)["sha256"]
            == approval["fingerprint"]["sha256"]
        ):
            covered.add(test["id"])

    def check_ok(check):
        if check["status"] == "PASS":
            return True
        failing = [
            test["id"]
            for test in tests
            if test["check_id"] == check["id"] and test["outcome"] in FAILED
        ]
        return (
            check["status"] == "FAIL"
            and check["kind"] == "test"
            and check.get("runner_completed") is True
            and bool(failing)
            and all(item in covered for item in failing)
        )

    return covered, check_ok


def _exception_entries(tests, covered, active, attempt_id, worktree_path):
    entries = []
    for test in sorted(tests, key=lambda item: item["id"]):
        if test["id"] not in covered:
            continue
        approval = active[test["id"]]
        entries.append(
            {
                "approval_id": approval["approval_id"],
                "test_id": test["id"],
                "baseline_attempt_id": approval["attempt_id"],
                "baseline_report_sha256": approval["report_sha256"],
                "baseline_fingerprint_sha256": approval["fingerprint"]["sha256"],
                "current_fingerprint_sha256": _fingerprint(
                    test["failure"]["evidence"], worktree_path
                )["sha256"],
                "baseline_log_path": f"gate/{approval['attempt_id']}/checks.stdout.txt",
                "current_log_path": f"gate/{attempt_id}/checks.stdout.txt",
            }
        )
    return entries


def _baseline_ids(job_dir, events, g0):
    _, completed, _ = _last_baseline(events)
    attempt = completed["attempt_id"]
    _reject_job_paths(job_dir, "gate", attempt)
    content = _read_regular(job_dir / completed["report_path"], ConfigurationError)
    if (
        completed["report_path"] != f"gate/{attempt}/gate-report.json"
        or _sha256(content) != g0["baseline_report_sha256"]
    ):
        raise ConfigurationError("the accepted baseline report changed")
    return {item["id"] for item in _load_json(content, "baseline report")["tests"]}


def evaluate_gate_v2(factory_root, job_id, base_sha, mode, slice_id, record=False):
    if mode == "fast" and not slice_id:
        raise ConfigurationError("a workflow 2 fast Gate requires --slice")
    if mode == "full" and slice_id is not None:
        raise ConfigurationError("a workflow 2 full Gate does not accept --slice")
    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    with _job_lock(job_dir):
        return _gate(factory_root, job_dir, job_id, base_sha, mode, slice_id, record)


def _ancestor(worktree, ancestor, descendant):
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ancestor, descendant],
        cwd=worktree,
        capture_output=True,
    )
    return result.returncode == 0


def _passed_slices(events, plan_seq):
    return [
        item
        for item in events
        if item["seq"] > plan_seq
        and item["type"] == "SLICE_GATE_RECORDED"
        and item["verdict"] in PASSING
    ]


def _batch(events, plan_seq, gate_type, slice_id):
    """Return the started attempts of the stage's open batch and how many reviews preceded it."""
    stage = [
        item
        for item in events
        if item["seq"] > plan_seq
        and item["type"] in {"GATE_ATTEMPT_STARTED", "GATE_REVIEW_APPROVED"}
        and item["plan_seq"] == plan_seq
        and item["gate_type"] == gate_type
        and item["slice_id"] == slice_id
    ]
    reviews = [item for item in stage if item["type"] == "GATE_REVIEW_APPROVED"]
    floor = reviews[-1]["seq"] if reviews else 0
    started = [
        item for item in stage if item["type"] == "GATE_ATTEMPT_STARTED" and item["seq"] > floor
    ]
    return started, len(reviews)


def _check_record_target(job, events, plan_event, ordered, worktree, base_sha, mode, slice_id, gate_base):
    """Refuse a recorded Gate that cannot advance the workflow before anything runs."""
    passed = _passed_slices(events, plan_event["seq"])
    head = _git_head(worktree)
    if mode == "full":
        if job.state != "GATE":
            raise ConfigurationError("a recorded final Gate requires every slice to have passed")
        if not _ancestor(worktree, passed[-1]["head_sha"], head):
            raise ConfigurationError("the final head must contain the last passed slice")
        require_gate_attempt_available(events, plan_event, "feature_validation", None)
        return len(passed)
    if job.state != "BUILDING" or len(passed) >= len(ordered):
        raise ConfigurationError("a recorded slice Gate requires an unfinished BUILDING job")
    expected = ordered[len(passed)][1]["id"]
    if slice_id != expected:
        raise ConfigurationError(f"the next slice to record is {expected}")
    expected_base = passed[-1]["head_sha"] if passed else gate_base
    if base_sha != expected_base:
        raise ConfigurationError(f"a recorded slice Gate must use {expected_base} as its base")
    if head == base_sha or not _ancestor(worktree, base_sha, head):
        raise ConfigurationError("a recorded slice Gate needs a slice commit on top of its base")
    require_gate_attempt_available(events, plan_event, "slice", slice_id)
    return len(passed)


def _check_attempts(events, plan_event, gate_type, slice_id):
    started, _ = _batch(events, plan_event["seq"], gate_type, slice_id)
    if len(started) >= MAX_ATTEMPTS:
        raise GateAttemptsExhausted(
            f"{MAX_ATTEMPTS} Gate attempts are exhausted for this stage; "
            "a recorded `factory job gate-review approve` is required before another attempt"
        )


def _has_unresolved_attempt(events, plan_seq, gate_type, slice_id):
    started, _ = _batch(events, plan_seq, gate_type, slice_id)
    recorded = {
        event["attempt_id"]
        for event in events
        if event["type"] in RECORD_TYPES
    }
    return any(event["attempt_id"] not in recorded for event in started)


def require_gate_attempt_available(events, plan_event, gate_type, slice_id):
    if _has_unresolved_attempt(events, plan_event["seq"], gate_type, slice_id):
        raise FactoryError(
            "a prior Gate attempt has no recorded result; automatic retry is not safe"
        )
    _check_attempts(events, plan_event, gate_type, slice_id)


def approve_gate_review(factory_root, job_id, stage, slice_id, reason, approved):
    if not approved:
        raise ConfigurationError("gate review approval requires explicit --approve")
    reason = (reason or "").strip()
    actor = getpass.getuser().strip()
    if not reason or not actor:
        raise ConfigurationError("gate review approval requires a local actor and a reason")
    if stage == "slice" and not slice_id:
        raise ConfigurationError("a slice gate review requires --slice")
    if stage == "final" and slice_id is not None:
        raise ConfigurationError("a final gate review does not accept --slice")
    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    if not is_workflow_2(factory_root, job_id):
        raise ConfigurationError("gate review requires a workflow 2 job")
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        job, events = _read_event_log(job_dir / "events.jsonl", job_id)
        if job.state not in {"BUILDING", "GATE"}:
            raise ConfigurationError("a gate review requires a BUILDING or GATE job")
        plans = [item for item in events if item["type"] == "PLAN_APPROVED"]
        done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
        if not plans or not done or plans[-1]["seq"] < done[-1]["seq"]:
            raise ConfigurationError("an approved slice plan is required before a gate review")
        plan_event = plans[-1]
        plan = _load_json(
            _read_regular(job_dir / plan_event["plan_path"], ConfigurationError), "slice plan"
        )
        ordered = [item["id"] for feature in plan["features"] for item in feature["slices"]]
        passed = _passed_slices(events, plan_event["seq"])
        if stage == "final":
            gate_type, state_ok = "feature_validation", job.state == "GATE"
        else:
            gate_type = "slice"
            state_ok = (
                job.state == "BUILDING"
                and len(passed) < len(ordered)
                and ordered[len(passed)] == slice_id
            )
        if not state_ok:
            raise ConfigurationError("the job is not waiting on the requested gate stage")
        started, batch = _batch(events, plan_event["seq"], gate_type, slice_id)
        if _has_unresolved_attempt(events, plan_event["seq"], gate_type, slice_id):
            raise FactoryError(
                "a prior Gate attempt has no recorded result; review cannot be approved safely"
            )
        if len(started) < MAX_ATTEMPTS:
            raise ConfigurationError("the attempt batch for this stage is not exhausted")
        updated = job.model_copy(update={"updated_at": _timestamp()})
        _append_event(
            job_dir,
            current,
            updated,
            "GATE_REVIEW_APPROVED",
            reason,
            {
                "gate_type": gate_type,
                "slice_id": slice_id,
                "plan_seq": plan_event["seq"],
                "batch": batch,
                "attempt_ids": [item["attempt_id"] for item in started],
            },
        )
        return {"gate_review": {"stage": stage, "slice_id": slice_id, "batch": batch}}


def _record(job_dir, job_id, last_seq, plan_event, mode, passed_count, ordered, report, report_path):
    current = _read_job_contents(job_dir, job_id)
    if current["last_event"]["seq"] != last_seq:
        raise FactoryError("the job journal changed during the Gate")
    job = JobRecord.model_validate(current["job"])
    passing = report["verdict"] in PASSING
    if mode == "full":
        state = "REVIEW" if passing else "GATE"
    else:
        state = "GATE" if passing and passed_count + 1 == len(ordered) else "BUILDING"
    updated = job.model_copy(
        update={"state": state, "resume_state": None, "updated_at": _timestamp()}
    )
    details = {
        "attempt_id": report["attempt_id"],
        "gate_type": report["gate_type"],
        "slice_id": report["slice_id"],
        "plan_seq": plan_event["seq"],
        "report_path": f"gate/{report['attempt_id']}/gate-report.json",
        "report_sha256": _sha256(report_path.read_bytes()),
        "gate_base_sha": report["gate_base_sha"],
        "comparison_base_sha": report["comparison_base_sha"],
        "head_sha": report["head_sha"],
        "verdict": report["verdict"],
        "approval_ids": [item["approval_id"] for item in report["exceptions"]],
    }
    kind = "FINAL_GATE_RECORDED" if mode == "full" else "SLICE_GATE_RECORDED"
    persisted = _append_event(
        job_dir, current, updated, kind, f"Gate recorded: {report['verdict']}", details
    )
    return {"seq": persisted["last_event"]["seq"], "type": kind, "state": state}


def _started_ok(events, event):
    starts = [
        item
        for item in events
        if item["type"] == "GATE_ATTEMPT_STARTED" and item["attempt_id"] == event["attempt_id"]
    ]
    return (
        len(starts) == 1
        and events[-1]["seq"] == starts[0]["seq"]
        and all(
            starts[0][key] == event[key]
            for key in ("plan_seq", "gate_type", "slice_id", "comparison_base_sha")
        )
    )


def _stage_state(job_dir, events, job, gate_type, slice_id):
    """Return the plan and checkpoint events and the expected base when the stage is current."""
    plans = [item for item in events if item["type"] == "PLAN_APPROVED"]
    done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
    if not plans or not done or plans[-1]["seq"] < done[-1]["seq"]:
        return None
    plan_event, checkpoint = plans[-1], done[-1]
    plan = _load_json(_read_regular(job_dir / plan_event["plan_path"], ConfigurationError), "plan")
    ordered = [item["id"] for feature in plan["features"] for item in feature["slices"]]
    passed = _passed_slices(events, plan_event["seq"])
    if gate_type == "feature_validation":
        ok = job.state == "GATE" and slice_id is None and len(passed) == len(ordered)
        base = plan_event["setup_commit"]
    else:
        ok = (
            gate_type == "slice"
            and job.state == "BUILDING"
            and len(passed) < len(ordered)
            and slice_id == ordered[len(passed)]
        )
        base = passed[-1]["head_sha"] if passed else plan_event["setup_commit"]
    return (plan_event, base) if ok else None


def validate_gate_attempt_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    review = event["type"] == "GATE_REVIEW_APPROVED"
    _check(
        workflow_version == 2
        and set(event) == EVENT_KEYS | (REVIEW_FIELDS if review else START_FIELDS)
        and event_job == job.model_copy(update={"updated_at": event_job.updated_at}),
        job_id,
        "gate attempt event",
    )
    stage = _stage_state(job_dir, events, job, event["gate_type"], event["slice_id"])
    _check(stage is not None and event["plan_seq"] == stage[0]["seq"], job_id, "gate stage")
    started, batch = _batch(events, stage[0]["seq"], event["gate_type"], event["slice_id"])
    if review:
        _check(
            isinstance(event["reason"], str)
            and event["reason"].strip() != ""
            and isinstance(event["actor"], str)
            and event["actor"].strip() != ""
            and not _has_unresolved_attempt(
                events, stage[0]["seq"], event["gate_type"], event["slice_id"]
            )
            and len(started) == MAX_ATTEMPTS
            and event["attempt_ids"] == [item["attempt_id"] for item in started]
            and event["batch"] == batch,
            job_id,
            "gate review",
        )
        return
    attempt = event["attempt_id"]
    _check(
        isinstance(attempt, str)
        and str(_uuid(attempt)) == attempt
        and not any(
            item["type"] == "GATE_ATTEMPT_STARTED" and item["attempt_id"] == attempt
            for item in events
        )
        and event["comparison_base_sha"] == stage[1]
        and not _has_unresolved_attempt(
            events, stage[0]["seq"], event["gate_type"], event["slice_id"]
        )
        and len(started) < MAX_ATTEMPTS,
        job_id,
        "gate attempt",
    )


def validate_gate_record_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    final = event["type"] == "FINAL_GATE_RECORDED"
    plans = [item for item in events if item["type"] == "PLAN_APPROVED"]
    done = [item for item in events if item["type"] == "CHECKPOINT_COMPLETED"]
    _check(
        workflow_version == 2
        and bool(plans)
        and bool(done)
        and plans[-1]["seq"] > done[-1]["seq"]
        and set(event) == EVENT_KEYS | RECORD_FIELDS
        and job.state == ("GATE" if final else "BUILDING")
        and event["verdict"] in {"PASS", "PASS_WITH_EXCEPTION", "FAIL"},
        job_id,
        "gate record",
    )
    plan_event, checkpoint = plans[-1], done[-1]
    passed = _passed_slices(events, plan_event["seq"])
    plan = _load_json(_read_regular(job_dir / plan_event["plan_path"], ConfigurationError), "plan")
    ordered = [item["id"] for feature in plan["features"] for item in feature["slices"]]
    passing = event["verdict"] in PASSING
    if final:
        state = "REVIEW" if passing else "GATE"
        position_ok = (
            len(passed) == len(ordered)
            and event["slice_id"] is None
            and event["comparison_base_sha"] == plan_event["setup_commit"]
            and event["gate_type"] == "feature_validation"
        )
    else:
        state = "GATE" if passing and len(passed) + 1 == len(ordered) else "BUILDING"
        expected_base = passed[-1]["head_sha"] if passed else plan_event["setup_commit"]
        position_ok = (
            len(passed) < len(ordered)
            and event["slice_id"] == ordered[len(passed)]
            and event["comparison_base_sha"] == expected_base
            and event["gate_type"] == "slice"
        )
    attempt = event["attempt_id"]
    _check(
        position_ok
        and event["plan_seq"] == plan_event["seq"]
        and isinstance(attempt, str)
        and str(_uuid(attempt)) == attempt
        and _started_ok(events, event)
        and not any(
            item["type"] in RECORD_TYPES and item["attempt_id"] == attempt for item in events
        )
        and event["gate_base_sha"] == plan_event["setup_commit"]
        and isinstance(event["head_sha"], str)
        and COMMIT_SHA.fullmatch(event["head_sha"]) is not None
        and event["report_path"] == f"gate/{attempt}/gate-report.json"
        and event_job
        == job.model_copy(
            update={"state": state, "resume_state": None, "updated_at": event_job.updated_at}
        ),
        job_id,
        "gate record binding",
    )
    directory = _reject_job_paths(job_dir, "gate", attempt)
    content = _read_regular(job_dir / event["report_path"], ConfigurationError)
    _check(_sha256(content) == event["report_sha256"], job_id, "gate report hash")
    report = _load_json(content, "gate report")
    _check(
        content == (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
        and isinstance(report, dict)
        and set(report) == GATE_REPORT_KEYS
        and report["job_id"] == job_id
        and report["attempt_id"] == attempt
        and report["gate_type"] == event["gate_type"]
        and report["slice_id"] == event["slice_id"]
        and report["gate_base_sha"] == event["gate_base_sha"]
        and report["comparison_base_sha"] == event["comparison_base_sha"]
        and report["head_sha"] == event["head_sha"]
        and report["verdict"] == event["verdict"],
        job_id,
        "gate report binding",
    )
    g0, g1, tests, _ = _inputs(job_dir, events)
    inputs = report["inputs"]
    request_content = _read_regular(directory / "request.json", ConfigurationError)
    request = _load_json(request_content, "gate request")
    _check(
        request_content == _canonical(request)
        and request["request_sha256"] == _request_hash(request)
        and inputs["request_sha256"] == request["request_sha256"]
        and request["attempt_id"] == attempt
        and request["head_sha"] == event["head_sha"]
        and inputs["spec_sha256"] == g0["spec_sha256"]
        and inputs["tests_sha256"] == g1["manifest_sha256"]
        and inputs["slice_plan_sha256"] == plan_event["plan_sha256"]
        and inputs["scope_sha256"] == g0["scope_sha256"]
        and inputs["environment_sha256"] == g0["environment_sha256"]
        and _sha256(_read_regular(directory / "checks.stdout.txt")) == report["log_sha256"]["stdout"]
        and _sha256(_read_regular(directory / "checks.stderr.txt")) == report["log_sha256"]["stderr"],
        job_id,
        "gate report inputs",
    )
    results = report["tests"]
    failing = {test["id"] for test in results if test["outcome"] in FAILED}
    judged = (
        {test["id"] for test in results}
        if final
        else set(request["selected_ids"])
    )
    exceptions = report["exceptions"]
    exception_ids = [item["test_id"] for item in exceptions]
    approvals = {
        item["approval_id"]: item for item in events if item["type"] == "EXCEPTION_APPROVED"
    }
    if event["verdict"] == "FAIL":
        _check(
            exceptions == [] and event["approval_ids"] == [], job_id, "failed gate exceptions"
        )
        return
    covered_checks = {
        test["check_id"]: all(
            other["id"] in exception_ids
            for other in results
            if other["check_id"] == test["check_id"] and other["outcome"] in FAILED
        )
        for test in results
    }
    required_ok = all(
        check["status"] == "PASS"
        or (
            check["required"]
            and check["kind"] == "test"
            and check["runner_completed"] is True
            and covered_checks.get(check["id"], False)
            and check["status"] == "FAIL"
        )
        for check in report["checks"]
        if check["required"] and (final or check["kind"] != "test" or check["id"] in covered_checks)
    )
    _check(
        report["diagnostics"] == []
        and report["discovery"]["complete"] is True
        and all(
            test["outcome"] == "PASS" or test["id"] in exception_ids
            for test in results
            if test["id"] in judged
        )
        and (not final or failing <= set(exception_ids))
        and (not final or all(item["status"] == "PASS" for item in report["acceptance_criteria"]))
        and (not final or report["baseline_comparison"]["missing_ids"] == [])
        and required_ok,
        job_id,
        "passing gate report",
    )
    if event["verdict"] == "PASS":
        _check(
            exceptions == [] and event["approval_ids"] == [] and not (failing & judged),
            job_id,
            "passing gate exceptions",
        )
        return
    by_test = {test["id"]: test for test in results}
    active = {item for item in g0["approval_ids"]}
    _check(
        bool(exceptions)
        and exception_ids == sorted(exception_ids)
        and len(set(exception_ids)) == len(exception_ids)
        and event["approval_ids"] == sorted(item["approval_id"] for item in exceptions),
        job_id,
        "gate exceptions",
    )
    for item in exceptions:
        approval = approvals.get(item["approval_id"])
        test = by_test.get(item["test_id"])
        fingerprint = (
            _fingerprint(test["failure"]["evidence"], job.worktree_path)["sha256"]
            if test is not None and test["outcome"] == "ASSERTION_FAILURE"
            else None
        )
        _check(
            set(item)
            == {
                "approval_id",
                "test_id",
                "baseline_attempt_id",
                "baseline_report_sha256",
                "baseline_fingerprint_sha256",
                "current_fingerprint_sha256",
                "baseline_log_path",
                "current_log_path",
            }
            and approval is not None
            and item["approval_id"] in active
            and approval["test_id"] == item["test_id"]
            and item["test_id"] not in tests
            and fingerprint is not None
            and test["failure"]["category"] == approval["category"]
            and item["baseline_attempt_id"] == approval["attempt_id"]
            and item["baseline_report_sha256"] == approval["report_sha256"]
            and item["baseline_fingerprint_sha256"] == approval["fingerprint"]["sha256"]
            and item["current_fingerprint_sha256"] == fingerprint
            and fingerprint == approval["fingerprint"]["sha256"]
            and item["baseline_log_path"] == f"gate/{approval['attempt_id']}/checks.stdout.txt"
            and item["current_log_path"] == f"gate/{attempt}/checks.stdout.txt",
            job_id,
            "gate exception",
        )


def _gate(factory_root, job_dir, job_id, base_sha, mode, slice_id, record=False):
    current = _read_job_contents(job_dir, job_id)
    job = JobRecord.model_validate(current["job"])
    _, events = _read_event_log(job_dir / "events.jsonl", job_id)
    if job.state not in {"TESTS_RED_OK", "BUILDING", "GATE"}:
        raise FactoryError("the Gate requires a workflow 2 job with a completed test checkpoint")
    checkpoint = require_verified_checkpoint(factory_root, job_dir, current, events)
    plans = [
        item
        for item in events
        if item["type"] == "PLAN_APPROVED" and item["seq"] > checkpoint["seq"]
    ]
    if not plans:
        raise FactoryError("an approved slice plan is required before the Gate")
    plan_event = plans[-1]
    g0, g1, tests, scope = _inputs(job_dir, events)
    plan_content = _read_regular(job_dir / plan_event["plan_path"], ConfigurationError)
    if _sha256(plan_content) != plan_event["plan_sha256"]:
        raise ConfigurationError("the approved slice plan changed")
    plan = _load_json(plan_content, "slice plan")
    project_root, worktree = _worktree(factory_root, job)
    _validate_base_sha(worktree, base_sha)
    gate_base = plan_event["setup_commit"]

    ordered = [(feature, item) for feature in plan["features"] for item in feature["slices"]]
    if mode == "full":
        if base_sha != gate_base:
            raise ConfigurationError("a full Gate must use the approved initializer setup as its base")
        feature_ids = [item["id"] for item in g0["features"]]
        selected = excluded = []
    else:
        position = next(
            (index for index, (_, item) in enumerate(ordered) if item["id"] == slice_id), None
        )
        if position is None:
            raise ConfigurationError(f"unknown slice: {slice_id}")
        if not _ancestor(worktree, gate_base, base_sha):
            raise ConfigurationError("the base must descend from the test checkpoint")
        feature_ids = [ordered[position][0]["id"]]
        selected = sorted(ordered[position][1]["test_ids"])
        excluded = sorted(
            test_id for _, item in ordered[position + 1:] for test_id in item["test_ids"]
        )

    active = _active_exceptions(events, g0)
    passed_count = 0
    if record:
        passed_count = _check_record_target(
            job, events, plan_event, ordered, worktree, base_sha, mode, slice_id, gate_base
        )

    adapter_started, _, _ = _last_baseline(events)
    adapter = load_approved_adapter(
        factory_root, project_root, adapter_started["adapter_revision_id"]
    )
    config = _load_model(factory_root / "config.json", FactoryConfig)
    secret_names = _validate_secret_env_vars(config)
    environment = capture_environment(adapter, worktree, secret_names)
    environment_sha256 = _sha256(_canonical(environment))
    if environment_sha256 != g0["environment_sha256"]:
        raise FactoryError("the environment changed since the accepted baseline")
    baseline_ids = _baseline_ids(job_dir, events, g0) if mode == "full" else set()
    manifest = _read_regular(job_dir / g1["manifest_path"], ConfigurationError)

    head = _git_head(worktree)
    attempt_id = str(uuid4())
    last_seq = events[-1]["seq"]
    if record:
        started = _append_event(
            job_dir,
            current,
            job.model_copy(update={"updated_at": _timestamp()}),
            "GATE_ATTEMPT_STARTED",
            "Gate attempt started",
            {
                "attempt_id": attempt_id,
                "gate_type": "slice" if mode == "fast" else "feature_validation",
                "slice_id": slice_id,
                "plan_seq": plan_event["seq"],
                "comparison_base_sha": base_sha,
            },
        )
        last_seq = started["last_event"]["seq"]
    gate_root = _reject_job_paths(job_dir, "gate")
    gate_root.mkdir(exist_ok=True)
    directory = gate_root / attempt_id
    directory.mkdir()
    adapter_mode = "slice" if mode == "fast" else "full"
    request = {
        "schema_version": 2,
        "job_id": job_id,
        "attempt_id": attempt_id,
        "mode": adapter_mode,
        "head_sha": head,
        "adapter_sha256": adapter.adapter_sha256,
        "selected_ids": selected,
        "excluded_ids": excluded,
        "manifest_path": str((job_dir / g1["manifest_path"]).resolve()) if selected else None,
        "manifest_sha256": g1["manifest_sha256"] if selected else None,
    }
    request["request_sha256"] = _request_hash(request)
    request_path = directory.resolve() / "request.json"
    _write_new(request_path, _canonical(request))
    _write_new(directory / "environment.json", _canonical(environment))
    started_at = _timestamp()
    clock = time.monotonic()

    diagnostics = []
    scope_violations = protected = changed = []
    if _git_status(worktree):
        diagnostics.append("worktree is not clean")
    for item in g1["candidate_paths"]:
        try:
            if _sha256((worktree / item["path"]).read_bytes()) != item["sha256"]:
                diagnostics.append(f"approved test file changed: {item['path']}")
        except OSError:
            diagnostics.append(f"approved test file is missing: {item['path']}")
    assessment = assess_changes(
        worktree, base_sha, scope["allowed_paths"], require_protected=False
    )
    changed = list(assessment.changed_paths)
    scope_violations = list(assessment.scope_violations)
    protected = list(assessment.protected_violations)
    diagnostics += [f"scope violation: {path}" for path in scope_violations]
    diagnostics += [f"protected path changed: {path}" for path in protected]

    run = None
    adapter_report = None
    stdout = stderr = b""
    if not diagnostics:
        try:
            run = run_approved_adapter(
                factory_root,
                project_root,
                ["--mode", adapter_mode, "--request", str(request_path)],
                worktree,
                adapter.revision_id,
            )
        except (ConfigurationError, FactoryError, OSError) as error:
            diagnostics.append(f"adapter could not run: {error}")
    if run is not None:
        stdout, stderr = run.stdout, run.stderr
        if run.error:
            diagnostics.append(f"adapter failed: {run.error}")
        elif run.exit_code != 0:
            diagnostics.append(f"adapter exited with code {run.exit_code}")
        else:
            try:
                if mode == "full":
                    adapter_report = _validate_adapter_report(stdout, request, adapter.config)
                else:
                    adapter_report = _slice_report(stdout, request, adapter.config)
                    diagnostics += _slice_proof(adapter_report, request, adapter.config)
            except ValueError as error:
                diagnostics.append(f"invalid adapter report: {error}")
        after_head = head
        try:
            after_head = _git_head(worktree)
            if after_head != head:
                diagnostics.append(f"HEAD changed during the run: {head} -> {after_head}")
            if _git_status(worktree):
                diagnostics.append("worktree changed during the run")
            for item in g1["candidate_paths"]:
                if _sha256((worktree / item["path"]).read_bytes()) != item["sha256"]:
                    diagnostics.append(f"approved test file changed during the run: {item['path']}")
        except (FactoryError, OSError) as error:
            diagnostics.append(f"cannot verify the worktree after the run: {error}")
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
    else:
        after_head = head
    _write_new(directory / "checks.stdout.txt", stdout)
    _write_new(directory / "checks.stderr.txt", stderr)

    configured = {check.id: check for check in adapter.config.checks}
    checks = test_results = []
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
        test_results = adapter_report["tests"]

    results = {test["id"]: test for test in test_results}
    acceptance = []
    comparison = None
    passed = adapter_report is not None and not diagnostics
    covered = set()
    check_ok = lambda check: check["status"] == "PASS"  # noqa: E731
    if adapter_report is not None:
        covered, check_ok = _qualify(test_results, active, set(tests), job.worktree_path)
        for test in test_results:
            approval = active.get(test["id"])
            if (
                approval is not None
                and test["id"] not in covered
                and test["outcome"] == "ASSERTION_FAILURE"
                and test["id"] not in tests
                and test["id"] not in excluded
            ):
                diagnostics.append(f"exception evidence changed: {test['id']}")
                passed = False
    if mode == "full" and adapter_report is not None:
        ids = set(results)
        comparison = {
            "added_ids": sorted(ids - baseline_ids),
            "retained_ids": sorted(ids & baseline_ids),
            "missing_ids": sorted(baseline_ids - ids),
            "retired": [],
        }
        diagnostics += [f"baseline test {item} is missing" for item in comparison["missing_ids"]]
        acceptance = _acceptance(g0["features"], tests, results)
        passed = (
            passed
            and not comparison["missing_ids"]
            and all(item["status"] == "PASS" for item in acceptance)
            and all(test["outcome"] == "PASS" or test["id"] in covered for test in test_results)
        )
    elif adapter_report is not None:
        fast = set(adapter.config.fast_regression_check_ids)
        judged = [
            test
            for test_id, test in results.items()
            if test_id not in excluded and (test_id in selected or test["check_id"] in fast)
        ]
        applied = {test["check_id"] for test in judged}
        passed = passed and all(test["outcome"] == "PASS" or test["id"] in covered for test in judged)
        checks_to_pass = [
            check
            for check in checks
            if check["required"] and (check["kind"] != "test" or check["id"] in applied | fast)
        ]
        passed = passed and all(check_ok(check) for check in checks_to_pass)
        covered = covered & {test["id"] for test in judged}
    if mode == "full":
        passed = passed and all(check_ok(check) for check in checks if check["required"])
    qualified = passed and bool(covered)
    verdict = "PASS_WITH_EXCEPTION" if qualified else "PASS" if passed else "FAIL"
    entries = (
        _exception_entries(test_results, covered, active, attempt_id, job.worktree_path)
        if qualified
        else []
    )
    report = {
        "schema_version": 2,
        "gate_type": "slice" if mode == "fast" else "feature_validation",
        "job_id": job_id,
        "attempt_id": attempt_id,
        "feature_ids": feature_ids,
        "slice_id": slice_id,
        "candidate_sha": None,
        "job_base_sha": g0["job_base_sha"],
        "gate_base_sha": gate_base,
        "comparison_base_sha": base_sha,
        "head_sha": after_head,
        "started_at": started_at,
        "completed_at": _timestamp(),
        "duration_ms": int((time.monotonic() - clock) * 1000),
        "inputs": {
            "spec_sha256": g0["spec_sha256"],
            "tests_sha256": g1["manifest_sha256"],
            "slice_plan_sha256": plan_event["plan_sha256"],
            "scope_sha256": g0["scope_sha256"],
            "adapter_sha256": adapter.adapter_sha256,
            "environment_sha256": environment_sha256,
            "request_sha256": request["request_sha256"],
        },
        "checks": checks,
        "tests": test_results,
        "acceptance_criteria": acceptance,
        "exceptions": entries,
        "baseline_comparison": comparison,
        "scope": {"changed_paths": changed, "violations": scope_violations},
        "protected_paths": {"violations": protected},
        "logs": {"stdout": "checks.stdout.txt", "stderr": "checks.stderr.txt"},
        "log_sha256": {"stdout": _sha256(stdout), "stderr": _sha256(stderr)},
        "risk": {"status": "DEFERRED"},
        "discovery": {"complete": adapter_report is not None, "test_count": len(test_results)},
        "diagnostics": diagnostics,
        "adapter": {
            "revision_id": adapter.revision_id,
            "exit_code": run.exit_code if run else None,
        },
        "verdict": verdict,
    }
    report_path = directory / "gate-report.json"
    _write_new(report_path, (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    recorded = None
    if record:
        recorded = _record(
            job_dir, job_id, last_seq, plan_event, mode, passed_count, ordered, report, report_path
        )
    return GateResult(verdict, report_path, report, recorded)
