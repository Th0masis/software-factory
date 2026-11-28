import getpass
import json
import os
import re
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .adapter import SHA256, _parse_json, _read_regular, _sha256, _write_new
from .baseline import EVENT_KEYS, _expect, _uuid
from .g0 import _current_g0, _g0_status, _read_input, parse_scope
from .gate import _matches_path, _normalize_patterns, _reject_json_constant
from .job import (
    ConfigurationError,
    FactoryError,
    FactoryConfig,
    JobRecord,
    _job_location,
    _job_lock,
    _load_model,
    _persist_event,
    _read_event_log,
    _read_job_contents,
    _strict_json_object,
    _worktree_path,
)
from .job import _initializer_run_dir
from .job import _record_slice_event as _record_event

TASK = ".factory/task.md"
REQUIRED_DENY = "shell(git commit)"
OUTCOMES = {"OK", "BUDGET", "TIMEOUT", "ERROR", "REJECTED"}
RUN_DIR = re.compile(r"runs/[1-9][0-9]*")
ARTIFACT_NAMES = ("stdout", "stderr", "usage", "session")
STARTED_FIELDS = {
    "run_id",
    "g0_id",
    "base_sha",
    "profile",
    "task_path",
    "task_sha256",
    "restart_of",
    "discarded",
}
COMPLETED_FIELDS = {
    "run_id",
    "g0_id",
    "outcome",
    "run_dir",
    "session_id",
    "artifacts",
    "manifest_path",
    "manifest_sha256",
    "diff_path",
    "diff_sha256",
}
G1_FIELDS = {
    "g0_id",
    "run_id",
    "manifest_path",
    "manifest_sha256",
    "diff_path",
    "diff_sha256",
    "candidate_paths",
    "protected_matches",
    "baseline_attempt_id",
    "baseline_report_sha256",
    "job_base_sha",
}


def _remove(path):
    path.unlink()


def _git(worktree, *arguments, ok=(0,)):
    done = subprocess.run(["git", *arguments], cwd=worktree, capture_output=True)
    if done.returncode not in ok:
        detail = done.stderr.decode("utf-8", "replace").strip()
        raise FactoryError(f"git {arguments[0]} failed: {detail}")
    return done.stdout


def _names(raw):
    return sorted(item.decode("utf-8") for item in raw.split(b"\0") if item)


def _head(worktree):
    return _git(worktree, "rev-parse", "HEAD").decode("utf-8").strip()


def _tracked_changes(worktree):
    return _names(_git(worktree, "diff", "--name-only", "-z", "--no-renames", "HEAD"))


def _untracked(worktree):
    names = set(_names(_git(worktree, "ls-files", "--others", "--exclude-standard", "-z")))
    names.discard(TASK)
    return sorted(names)


def _base_files(worktree, base_sha):
    return set(_names(_git(worktree, "ls-tree", "-r", "-z", "--name-only", base_sha)))


def _check_path(path, scope):
    parts = path.split("/")
    if (
        not isinstance(path, str)
        or not path
        or any(character in path for character in '\\*?[]:"<>|')
        or any(ord(character) < 32 for character in path)
        or path.startswith("/")
        or any(part in {"", ".", ".."} or part.endswith((" ", ".")) for part in parts)
        or any(part.lower() == ".git" for part in parts)
        or parts[0].lower() == ".factory"
    ):
        raise ConfigurationError(f"unsafe test path: {path!r}")
    for key in ("test_paths", "allowed_paths"):
        if not any(_matches_path(pattern, path) for pattern in scope[key]):
            raise ConfigurationError(f"test path is outside the approved {key}: {path}")


def _check_candidate(worktree, base_sha, scope):
    """Return ({path: sha256}) for the exact set of new test files, or raise."""
    if _head(worktree) != base_sha:
        raise FactoryError("HEAD moved away from the job base")
    changed = _tracked_changes(worktree)
    if changed:
        raise FactoryError(f"tracked files changed: {', '.join(changed)}")
    paths = _untracked(worktree)
    if not paths:
        raise FactoryError("the session created no new test files")
    existing = {name.lower() for name in _base_files(worktree, base_sha)}
    hashes = {}
    for path in paths:
        _check_path(path, scope)
        target = worktree / path
        if not stat.S_ISREG(os.lstat(target).st_mode):
            raise FactoryError(f"candidate is not a regular file: {path}")
        if path.lower() in existing:
            raise FactoryError(f"candidate already exists in the job base: {path}")
        hashes[path] = _sha256(target.read_bytes())
    return hashes


def _candidate_diff(worktree, paths):
    return b"".join(
        _git(
            worktree,
            "diff",
            "--no-index",
            "--binary",
            "--no-color",
            "--",
            "/dev/null",
            path,
            ok=(0, 1),
        )
        for path in sorted(paths)
    )


def _protected_matches(worktree, base_sha, paths):
    done = subprocess.run(
        ["git", "show", f"{base_sha}:.factory/protected.txt"],
        cwd=worktree,
        capture_output=True,
    )
    if done.returncode:
        return []
    patterns = _normalize_patterns(
        [
            line.strip()
            for line in done.stdout.decode("utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ],
        ".factory/protected.txt",
        required=False,
    )
    return sorted(
        path for path in paths if any(_matches_path(pattern, path) for pattern in patterns)
    )


def _check_tests(value, features, paths, hashed):
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "tests"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 2
        or not isinstance(value["tests"], list)
        or not value["tests"]
    ):
        raise ConfigurationError("test manifest must contain exactly schema_version 2 and tests")
    owner = {
        criterion: feature["id"]
        for feature in features
        for criterion in feature["acceptance_criteria"]
    }
    fields = {"id", "path", "acceptance_criteria"} | ({"sha256"} if hashed else set())
    seen = set()
    covered = set()
    file_hashes = {}
    for test in value["tests"]:
        if not isinstance(test, dict) or set(test) != fields:
            raise ConfigurationError(f"test entries must contain exactly {sorted(fields)}")
        test_id = test["id"]
        if (
            not isinstance(test_id, str)
            or not test_id
            or test_id != test_id.strip()
            or any(ord(character) < 32 for character in test_id)
            or test_id in seen
        ):
            raise ConfigurationError(f"invalid or duplicate test ID: {test_id!r}")
        seen.add(test_id)
        criteria = test["acceptance_criteria"]
        if (
            not isinstance(criteria, list)
            or not criteria
            or not all(isinstance(item, str) for item in criteria)
            or len(set(criteria)) != len(criteria)
            or any(item not in owner for item in criteria)
            or len({owner[item] for item in criteria}) != 1
        ):
            raise ConfigurationError(
                f"test {test_id} must map unique known acceptance criteria of one feature"
            )
        covered.update(criteria)
        if not isinstance(test["path"], str) or not test["path"]:
            raise ConfigurationError(f"test {test_id} has an invalid path")
        if hashed:
            if not isinstance(test["sha256"], str) or SHA256.fullmatch(test["sha256"]) is None:
                raise ConfigurationError(f"test {test_id} has an invalid sha256")
            if file_hashes.setdefault(test["path"], test["sha256"]) != test["sha256"]:
                raise ConfigurationError(f"tests in {test['path']} disagree on its sha256")
        else:
            file_hashes.setdefault(test["path"], None)
    if covered != set(owner):
        raise ConfigurationError(
            f"uncovered acceptance criteria: {', '.join(sorted(set(owner) - covered))}"
        )
    if paths is not None and set(file_hashes) != set(paths):
        raise ConfigurationError("test paths must be exactly the new files in the diff")
    if hashed and (
        [test["id"] for test in value["tests"]] != sorted(test["id"] for test in value["tests"])
        or any(test["acceptance_criteria"] != sorted(test["acceptance_criteria"]) for test in value["tests"])
    ):
        raise ConfigurationError("test manifest is not normalized")
    return file_hashes


def _manifest_bytes(tests, hashes):
    items = [
        {
            "id": test["id"],
            "path": test["path"],
            "acceptance_criteria": sorted(test["acceptance_criteria"]),
            "sha256": hashes[test["path"]],
        }
        for test in sorted(tests, key=lambda test: test["id"])
    ]
    return (
        json.dumps({"schema_version": 2, "tests": items}, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")


def parse_stored_manifest(content, features):
    value = _parse_json(content, ConfigurationError, "test manifest")
    hashes = _check_tests(value, features, None, True)
    if (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8") != content:
        raise ConfigurationError("test manifest is not in canonical form")
    return hashes


def _final_message(stdout_path):
    from .runner import _read_jsonl

    records, errors = _read_jsonl(stdout_path)
    if errors:
        raise ConfigurationError("Test Author output is invalid: " + "; ".join(errors))
    messages = [
        record.get("content") for record in records if record.get("type") == "assistant.message"
    ]
    if not messages or not isinstance(messages[-1], str):
        raise ConfigurationError("Test Author did not return a final assistant message")
    return messages[-1]


def _parse_answer(text, features, paths):
    try:
        value = json.loads(
            text, object_pairs_hook=_strict_json_object, parse_constant=_reject_json_constant
        )
    except (ValueError, TypeError) as error:
        raise ConfigurationError(
            f"Test Author final message must be one JSON object: {error}"
        ) from error
    _check_tests(value, features, paths, False)
    return value["tests"]


def _task(spec, scope, features):
    lines = [
        "# Test Author task",
        "",
        "Write failing acceptance tests for the approved specification below.",
        "",
        "## Rules",
        "- Create only NEW test files. Never modify, delete, rename or stage existing files.",
        "- New files must be regular files matching BOTH lists:",
        "  - test_paths: " + ", ".join(scope["test_paths"]),
        "  - allowed_paths: " + ", ".join(scope["allowed_paths"]),
        "- Do not run git commit, git add, git stash or git push. Do not touch .factory/ or .git/.",
        "- Follow the conventions of the existing tests in this repository.",
        "- Every acceptance criterion must be covered by at least one test.",
        "- One test may cover criteria of one feature only; every created file must be used by a test.",
        '- Your final message must be exactly one JSON object and nothing else:',
        '  {"schema_version": 2, "tests": [{"id": "<unique test id>", "path": "<new file>", '
        '"acceptance_criteria": ["AC-001"]}]}',
        "",
        "## Features",
    ]
    for feature in features:
        lines.append(f"- {feature['id']}: {', '.join(feature['acceptance_criteria'])}")
    lines += ["", "## Specification", "", spec.decode("utf-8")]
    return "\n".join(lines).encode("utf-8")


def _runs(events, g0_id):
    runs = []
    for event in events:
        if event["type"] == "TEST_AUTHOR_STARTED" and event["g0_id"] == g0_id:
            runs.append([event, None])
        elif event["type"] == "TEST_AUTHOR_COMPLETED" and event["g0_id"] == g0_id:
            runs[-1][1] = event
    return runs


def _parse_discard(content):
    value = _parse_json(content, ConfigurationError, "discard manifest")
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "files"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 2
        or not isinstance(value["files"], list)
    ):
        raise ConfigurationError("discard manifest must contain exactly schema_version 2 and files")
    seen = set()
    for item in value["files"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "sha256"}
            or not isinstance(item["path"], str)
            or not isinstance(item["sha256"], str)
            or SHA256.fullmatch(item["sha256"]) is None
            or item["path"] in seen
        ):
            raise ConfigurationError("discard manifest files need unique paths and sha256 values")
        seen.add(item["path"])
    return sorted(value["files"], key=lambda item: item["path"])


def _apply_discard(worktree, base_sha, scope, discard):
    for item in discard:
        _check_path(item["path"], scope)
    if _head(worktree) != base_sha:
        raise FactoryError("HEAD moved away from the job base")
    changed = _tracked_changes(worktree)
    if changed:
        raise FactoryError(f"tracked files changed, refusing to discard: {', '.join(changed)}")
    untracked = set(_untracked(worktree))
    existing = {name.lower() for name in _base_files(worktree, base_sha)}
    targets = []
    for item in discard:
        target = worktree / item["path"]
        if not os.path.lexists(target):
            continue
        if (
            not stat.S_ISREG(os.lstat(target).st_mode)
            or item["path"] not in untracked
            or item["path"].lower() in existing
            or _sha256(target.read_bytes()) != item["sha256"]
        ):
            raise FactoryError(f"{item['path']} is not the reviewed new file")
        targets.append(target)
    leftovers = sorted(untracked - {item["path"] for item in discard})
    if leftovers:
        raise FactoryError(f"unlisted new files remain: {', '.join(leftovers)}")
    for target in targets:
        _remove(target)


def _timestamp():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _artifacts(run_dir, relative, result):
    artifacts = {}
    if run_dir is None:
        return artifacts
    for name in ARTIFACT_NAMES:
        raw = result.paths.get(name)
        if not raw:
            continue
        path = Path(raw)
        if path.is_symlink() or not path.is_file():
            continue
        try:
            inside = path.resolve(strict=True).relative_to(run_dir)
        except (OSError, RuntimeError, ValueError):
            continue
        artifacts[name] = {
            "path": f"{relative}/{inside.as_posix()}",
            "sha256": _sha256(path.read_bytes()),
        }
    return artifacts


def _author_root(job_dir):
    root = job_dir / "test-author"
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise ConfigurationError(f"invalid Test Author directory: {root}")
    root.mkdir(exist_ok=True)
    return root


def _remove_task(task_file, content):
    if task_file.is_file() and not task_file.is_symlink():
        try:
            if task_file.read_bytes() == content:
                task_file.unlink()
                return True
        except OSError:
            return False
    return False


def run_test_author(factory_root, job_id):
    return _run(factory_root, job_id, None)


def restart_test_author(factory_root, job_id, discard_path, approved):
    if not approved:
        raise ConfigurationError("Test Author restart requires explicit --approve")
    discard = _parse_discard(_read_input(discard_path, "discard manifest"))
    return _run(factory_root, job_id, discard)


def _run(factory_root, job_id, discard):
    from .runner import run_agent

    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    restart = discard is not None
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        job = JobRecord.model_validate(current["job"])
        _, events = _read_event_log(job_dir / "events.jsonl", job_id)
        if current.get("workflow_version") != 2 or job.state != "SPEC_APPROVED":
            raise FactoryError("Test Author requires a workflow 2 job in SPEC_APPROVED")
        config = _load_model(factory_root / "config.json", FactoryConfig)
        profile_name = config.test_author_profile
        if profile_name is None or profile_name not in config.profiles:
            raise ConfigurationError("test_author_profile is not configured")
        profile = config.profiles[profile_name]
        effective_denies = set(config.runner.deny_tools + profile.deny_tools)
        if not {REQUIRED_DENY, "shell(git push)"} <= effective_denies:
            raise ConfigurationError(
                "the effective Test Author tool policy must deny git commit and git push"
            )
        g0, valid = _g0_status(events)
        if g0 is None or not valid:
            raise FactoryError("G0 is missing or invalidated by a later baseline attempt")
        runs = _runs(events, g0["g0_id"])
        if runs and not restart:
            raise FactoryError("the Test Author already ran for this G0; restart explicitly")
        if runs and runs[-1][1] is not None and runs[-1][1]["outcome"] == "OK":
            raise FactoryError("a valid candidate exists; it cannot be restarted")
        worktree = Path(job.worktree_path)
        if (
            job.worktree_status != "attached"
            or worktree.is_symlink()
            or not worktree.is_dir()
            or worktree.resolve() != _worktree_path(factory_root, job).resolve()
        ):
            raise ConfigurationError("Test Author worktree is missing or invalid")
        task_file = worktree / TASK
        factory_dir = worktree / ".factory"
        if factory_dir.is_symlink() or not factory_dir.is_dir() or os.path.lexists(task_file):
            raise ConfigurationError("Test Author task path is missing or already exists")
        _current_g0(
            factory_root, job_id, current, events, require_clean=not restart
        )

        base_sha = g0["job_base_sha"]
        scope = parse_scope(_read_regular(job_dir / g0["scope_path"], ConfigurationError))
        spec = _read_regular(job_dir / g0["spec_path"], ConfigurationError)
        if restart:
            _apply_discard(worktree, base_sha, scope, discard)
        if _head(worktree) != base_sha or _tracked_changes(worktree) or _untracked(worktree):
            raise FactoryError("Test Author requires a clean worktree at the job base")

        task = _task(spec, scope, g0["features"])
        run_id = str(uuid4())
        directory = _author_root(job_dir) / run_id
        directory.mkdir()
        _write_new(directory / "task.md", task)
        try:
            _write_new(task_file, task)
        except OSError:
            (directory / "task.md").unlink()
            directory.rmdir()
            raise
        try:
            _record_event(
                job_dir,
                current,
                "TEST_AUTHOR_STARTED",
                "Test Author session started",
                {
                    "run_id": run_id,
                    "g0_id": g0["g0_id"],
                    "base_sha": base_sha,
                    "profile": profile_name,
                    "task_path": f"test-author/{run_id}/task.md",
                    "task_sha256": _sha256(task),
                    "restart_of": runs[-1][0]["run_id"] if runs else None,
                    "discarded": discard or [],
                },
            )
        except BaseException:
            _remove_task(task_file, task)
            raise

    result = None
    error = None
    unchanged = False
    try:
        result = run_agent(profile.agent, profile, task_file, worktree, f"test-author-{job_id[:8]}")
    except (ConfigurationError, FactoryError, OSError) as exc:
        error = str(exc)
    finally:
        unchanged = _remove_task(task_file, task)

    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        last = current["last_event"]
        if last["type"] != "TEST_AUTHOR_STARTED" or last["run_id"] != run_id:
            raise FactoryError("job changed during the Test Author session")
        outcome, message = "OK", None
        run_dir = relative = session_id = None
        artifacts = {}
        manifest = diff = None
        if error is not None:
            outcome, message = "ERROR", error
        else:
            session_id = result.session_id
            try:
                run_dir, relative = _initializer_run_dir(
                    job_dir, result, required=result.outcome == "OK"
                )
            except ConfigurationError as exc:
                outcome, message = "ERROR", str(exc)
            else:
                artifacts = _artifacts(run_dir, relative, result)
                if result.outcome != "OK":
                    outcome = result.outcome if result.outcome in {"BUDGET", "TIMEOUT"} else "ERROR"
                    message = result.error or result.outcome
        if outcome == "OK":
            try:
                if not unchanged:
                    raise FactoryError("Test Author changed or removed its task file")
                hashes = _check_candidate(worktree, base_sha, scope)
                stdout = Path(result.paths.get("stdout", ""))
                if not stdout.is_absolute() or stdout.is_symlink() or not stdout.is_file():
                    raise ConfigurationError("Test Author output is missing or invalid")
                stdout.resolve(strict=True).relative_to(run_dir)
                tests = _parse_answer(_final_message(stdout), g0["features"], hashes)
                manifest = _manifest_bytes(tests, hashes)
                diff = _candidate_diff(worktree, hashes)
            except (ConfigurationError, FactoryError, OSError, ValueError, UnicodeError) as exc:
                outcome, message = "REJECTED", str(exc)
        details = {
            "run_id": run_id,
            "g0_id": g0["g0_id"],
            "outcome": outcome,
            "run_dir": relative,
            "session_id": session_id,
            "artifacts": artifacts,
            "manifest_path": None,
            "manifest_sha256": None,
            "diff_path": None,
            "diff_sha256": None,
        }
        if outcome == "OK":
            _write_new(directory / "manifest.json", manifest)
            _write_new(directory / "candidate.diff", diff)
            details.update(
                {
                    "manifest_path": f"test-author/{run_id}/manifest.json",
                    "manifest_sha256": _sha256(manifest),
                    "diff_path": f"test-author/{run_id}/candidate.diff",
                    "diff_sha256": _sha256(diff),
                }
            )
        reason = f"Test Author session {outcome}" + (f": {message}" if message else "")
        _record_event(job_dir, current, "TEST_AUTHOR_COMPLETED", reason, details)
    return {
        "outcome": outcome,
        "run_id": run_id,
        "message": message,
        "manifest_path": details["manifest_path"],
        "diff_path": details["diff_path"],
    }


def approve_g1(factory_root, job_id, manifest_path, approved):
    if not approved:
        raise ConfigurationError("G1 approval requires explicit --approve")
    actor = getpass.getuser().strip()
    if not actor:
        raise ConfigurationError("G1 approval requires a local actor")
    supplied = _read_input(manifest_path, "test manifest")
    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        job = JobRecord.model_validate(current["job"])
        _, events = _read_event_log(job_dir / "events.jsonl", job_id)
        if current.get("workflow_version") != 2 or job.state != "SPEC_APPROVED":
            raise FactoryError("G1 requires a workflow 2 job in SPEC_APPROVED")
        g0, valid = _g0_status(events)
        if g0 is None or not valid:
            raise FactoryError("G0 is missing or invalidated by a later baseline attempt")
        runs = _runs(events, g0["g0_id"])
        if not runs or runs[-1][1] is None or runs[-1][1]["outcome"] != "OK":
            raise FactoryError("there is no valid Test Author candidate to approve")
        completed = runs[-1][1]
        stored = _read_regular(job_dir / completed["manifest_path"], ConfigurationError)
        if supplied != stored:
            raise ConfigurationError(
                "the manifest must be byte-identical to the Factory-generated candidate manifest"
            )
        manifest = parse_stored_manifest(stored, g0["features"])

        worktree = Path(job.worktree_path)
        if (
            job.worktree_status != "attached"
            or worktree.is_symlink()
            or not worktree.is_dir()
            or worktree.resolve() != _worktree_path(factory_root, job).resolve()
        ):
            raise ConfigurationError("G1 worktree is missing or invalid")
        base_sha = g0["job_base_sha"]
        scope = parse_scope(_read_regular(job_dir / g0["scope_path"], ConfigurationError))
        if os.path.lexists(worktree / TASK):
            raise FactoryError("the Test Author task file is still present")
        hashes = _check_candidate(worktree, base_sha, scope)
        if hashes != manifest:
            raise FactoryError("the worktree no longer matches the candidate manifest")
        diff = _candidate_diff(worktree, hashes)
        if _sha256(diff) != completed["diff_sha256"]:
            raise FactoryError("the worktree diff no longer matches the candidate diff")

        timestamp = _timestamp()
        updated = job.model_copy(
            update={"state": "TESTS_WRITTEN", "resume_state": None, "updated_at": timestamp}
        )
        details = {
            "g0_id": g0["g0_id"],
            "run_id": completed["run_id"],
            "manifest_path": completed["manifest_path"],
            "manifest_sha256": completed["manifest_sha256"],
            "diff_path": completed["diff_path"],
            "diff_sha256": completed["diff_sha256"],
            "candidate_paths": [
                {"path": path, "sha256": digest} for path, digest in sorted(hashes.items())
            ],
            "protected_matches": _protected_matches(worktree, base_sha, hashes),
            "baseline_attempt_id": g0["baseline_attempt_id"],
            "baseline_report_sha256": g0["baseline_report_sha256"],
            "job_base_sha": base_sha,
        }
        event = {
            "seq": current["last_event"]["seq"] + 1,
            "ts": timestamp,
            "job_id": job_id,
            "type": "G1_APPROVED",
            "actor": actor,
            "reason": "Test candidate approved (G1)",
            "data": updated.model_dump(mode="json"),
            **details,
        }
        result = _persist_event(job_dir, event, updated)
        return {**result, "g1": details}


def _valid_uuid(value):
    return isinstance(value, str) and _uuid(value) is not None and str(_uuid(value)) == value


def _check_artifacts(job_dir, run_dir, artifacts, job_id):
    _expect(
        isinstance(artifacts, dict) and set(artifacts) <= set(ARTIFACT_NAMES),
        job_id,
        "Test Author artifacts",
    )
    for item in artifacts.values():
        _expect(
            isinstance(item, dict)
            and set(item) == {"path", "sha256"}
            and isinstance(item["path"], str)
            and item["path"].startswith(f"{run_dir}/")
            and re.fullmatch(r"[A-Za-z0-9._-]+", item["path"][len(run_dir) + 1:]) is not None
            and isinstance(item["sha256"], str)
            and SHA256.fullmatch(item["sha256"]) is not None
            and _sha256(_read_regular(job_dir / item["path"], ConfigurationError))
            == item["sha256"],
            job_id,
            "Test Author artifact",
        )


def _check_stored(job_dir, event, job_id, features):
    run_id = event["run_id"]
    _expect(
        event["manifest_path"] == f"test-author/{run_id}/manifest.json"
        and event["diff_path"] == f"test-author/{run_id}/candidate.diff"
        and all(
            isinstance(event[key], str) and SHA256.fullmatch(event[key])
            for key in ("manifest_sha256", "diff_sha256")
        ),
        job_id,
        "Test Author candidate paths",
    )
    manifest = _read_regular(job_dir / event["manifest_path"], ConfigurationError)
    diff = _read_regular(job_dir / event["diff_path"], ConfigurationError)
    _expect(
        _sha256(manifest) == event["manifest_sha256"] and _sha256(diff) == event["diff_sha256"],
        job_id,
        "Test Author candidate hash",
    )
    return parse_stored_manifest(manifest, features)


def validate_author_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    kind = event["type"]
    if kind == "G1_APPROVED":
        return _validate_g1(job_dir, events, event, event_job, job, workflow_version)
    started = kind == "TEST_AUTHOR_STARTED"
    _expect(
        workflow_version == 2
        and job.state == "SPEC_APPROVED"
        and job.worktree_status == "attached"
        and event_job == job
        and set(event) == EVENT_KEYS | (STARTED_FIELDS if started else COMPLETED_FIELDS),
        job_id,
        "Test Author event",
    )
    g0, valid = _g0_status(events)
    run_id = event["run_id"]
    _expect(
        g0 is not None and valid and g0["g0_id"] == event["g0_id"] and _valid_uuid(run_id),
        job_id,
        "Test Author G0 binding",
    )
    runs = _runs(events, g0["g0_id"])
    if started:
        previous = runs[-1] if runs else None
        discarded = event["discarded"]
        _expect(
            all(item["run_id"] != run_id for item in events if item["type"] == "TEST_AUTHOR_STARTED")
            and event["base_sha"] == g0["job_base_sha"]
            and isinstance(event["profile"], str)
            and event["profile"]
            and event["restart_of"] == (previous[0]["run_id"] if previous else None)
            and (previous is None or previous[1] is None or previous[1]["outcome"] != "OK")
            and event["task_path"] == f"test-author/{run_id}/task.md"
            and isinstance(event["task_sha256"], str)
            and SHA256.fullmatch(event["task_sha256"]) is not None
            and isinstance(discarded, list)
            and all(
                isinstance(item, dict)
                and set(item) == {"path", "sha256"}
                and isinstance(item["path"], str)
                and isinstance(item["sha256"], str)
                and SHA256.fullmatch(item["sha256"]) is not None
                for item in discarded
            )
            and _sha256(_read_regular(job_dir / event["task_path"], ConfigurationError))
            == event["task_sha256"],
            job_id,
            "Test Author start",
        )
        return
    _expect(
        events[-1]["type"] == "TEST_AUTHOR_STARTED"
        and events[-1]["run_id"] == run_id
        and events[-1]["g0_id"] == g0["g0_id"]
        and event["outcome"] in OUTCOMES
        and (event["session_id"] is None or isinstance(event["session_id"], str))
        and (event["run_dir"] is None or RUN_DIR.fullmatch(str(event["run_dir"])) is not None),
        job_id,
        "Test Author completion",
    )
    if event["run_dir"] is None:
        _expect(event["artifacts"] == {}, job_id, "Test Author artifacts")
    else:
        _check_artifacts(job_dir, event["run_dir"], event["artifacts"], job_id)
    if event["outcome"] == "OK":
        _expect(event["run_dir"] is not None, job_id, "Test Author run directory")
        _check_stored(job_dir, event, job_id, g0["features"])
    else:
        _expect(
            all(
                event[key] is None
                for key in ("manifest_path", "manifest_sha256", "diff_path", "diff_sha256")
            ),
            job_id,
            "Test Author failure artifacts",
        )


def _validate_g1(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    _expect(
        workflow_version == 2
        and job.state == "SPEC_APPROVED"
        and job.worktree_status == "attached"
        and set(event) == EVENT_KEYS | G1_FIELDS
        and event_job
        == job.model_copy(
            update={
                "state": "TESTS_WRITTEN",
                "resume_state": None,
                "updated_at": event_job.updated_at,
            }
        ),
        job_id,
        "G1 event",
    )
    g0, valid = _g0_status(events)
    runs = _runs(events, event["g0_id"]) if g0 is not None else []
    completed = runs[-1][1] if runs else None
    _expect(
        valid
        and g0["g0_id"] == event["g0_id"]
        and completed is not None
        and completed["outcome"] == "OK"
        and all(
            event[key] == completed[key]
            for key in (
                "run_id",
                "manifest_path",
                "manifest_sha256",
                "diff_path",
                "diff_sha256",
            )
        )
        and event["job_base_sha"] == g0["job_base_sha"]
        and event["baseline_attempt_id"] == g0["baseline_attempt_id"]
        and event["baseline_report_sha256"] == g0["baseline_report_sha256"],
        job_id,
        "G1 binding",
    )
    hashes = _check_stored(job_dir, completed, job_id, g0["features"])
    matches = event["protected_matches"]
    _expect(
        event["candidate_paths"]
        == [{"path": path, "sha256": digest} for path, digest in sorted(hashes.items())]
        and isinstance(matches, list)
        and matches == sorted(matches)
        and set(matches) <= set(hashes),
        job_id,
        "G1 candidate",
    )
