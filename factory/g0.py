import getpass
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .adapter import SHA256, _canonical, _parse_json, _read_regular, _sha256, _write_new
from .baseline import COMMIT_SHA, EVENT_KEYS, _expect, _prepare_attempt, _uuid
from .gate import _normalize_patterns
from .job import (
    ConfigurationError,
    FactoryError,
    JobRecord,
    _job_location,
    _job_lock,
    _persist_event,
    _read_event_log,
    _read_job_contents,
)

SECTION_HEADING = "## Acceptance Criteria"
FEATURE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
CRITERION = re.compile(r"- (AC-[0-9]{3,}): (\S.*)")
SCOPE_KEYS = {"schema_version", "allowed_paths", "test_paths"}
G0_FIELDS = {
    "g0_id",
    "spec_path",
    "spec_sha256",
    "scope_path",
    "scope_sha256",
    "features",
    "job_base_sha",
    "environment_sha256",
    "baseline_attempt_id",
    "baseline_report_sha256",
    "baseline_disposition",
    "approval_ids",
}


def parse_acceptance_criteria(content):
    """Return [{"id", "acceptance_criteria"}] for the single AC section, or raise."""
    try:
        lines = content.decode("utf-8").splitlines()
    except UnicodeDecodeError as error:
        raise ConfigurationError("spec must be valid UTF-8") from error
    starts = [index for index, line in enumerate(lines) if line.rstrip() == SECTION_HEADING]
    if len(starts) != 1:
        raise ConfigurationError(f"spec must contain exactly one '{SECTION_HEADING}' section")
    features = []
    seen_features = set()
    seen_criteria = set()
    for line in lines[starts[0] + 1:]:
        line = line.rstrip()
        if line.startswith("## "):
            break
        if not line:
            continue
        if line.startswith("### "):
            feature_id = line[4:]
            if FEATURE_ID.fullmatch(feature_id) is None or feature_id in seen_features:
                raise ConfigurationError(f"invalid or duplicate feature ID: {feature_id}")
            seen_features.add(feature_id)
            features.append({"id": feature_id, "acceptance_criteria": []})
            continue
        match = CRITERION.fullmatch(line)
        if match is None:
            raise ConfigurationError(f"malformed acceptance criteria line: {line}")
        if not features:
            raise ConfigurationError(f"criterion {match[1]} is not under a feature heading")
        if match[1] in seen_criteria:
            raise ConfigurationError(f"duplicate acceptance criterion: {match[1]}")
        seen_criteria.add(match[1])
        features[-1]["acceptance_criteria"].append(match[1])
    if not features or any(not feature["acceptance_criteria"] for feature in features):
        raise ConfigurationError("every feature needs at least one acceptance criterion")
    return features


def parse_scope(content):
    value = _parse_json(content, ConfigurationError, "scope")
    if (
        not isinstance(value, dict)
        or set(value) != SCOPE_KEYS
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 2
    ):
        raise ConfigurationError(
            "scope must contain exactly schema_version 2, allowed_paths and test_paths"
        )
    _normalize_patterns(value["allowed_paths"], "scope allowed_paths", required=True)
    _normalize_patterns(value["test_paths"], "scope test_paths", required=True)
    return value


def _read_input(path, label):
    path = Path(path)
    if path.is_symlink():
        raise ConfigurationError(f"{label} path must not be a symlink")
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ConfigurationError(f"invalid {label} path: {path}") from error
    return _read_regular(path, ConfigurationError)


def _g0_status(events):
    """Return the latest G0 event and whether it still refers to the last baseline attempt."""
    approvals = [item for item in events if item["type"] == "G0_APPROVED"]
    if not approvals:
        return None, False
    starts = [item for item in events if item["type"] == "BASELINE_STARTED"]
    return approvals[-1], bool(starts) and starts[-1]["attempt_id"] == approvals[-1][
        "baseline_attempt_id"
    ]


def _last_baseline(events):
    """Return (started, completed, accepted) of the last attempt; accepted may be None."""
    starts = [item for item in events if item["type"] == "BASELINE_STARTED"]
    if not starts:
        return None, None, None
    attempt_id = starts[-1]["attempt_id"]

    def find(kind):
        return next(
            (item for item in events if item["type"] == kind and item["attempt_id"] == attempt_id),
            None,
        )

    return starts[-1], find("BASELINE_COMPLETED"), find("BASELINE_ACCEPTED")


def _invalidated_approvals(events):
    return {item["approval_id"] for item in events if item["type"] == "EXCEPTION_INVALIDATED"}


def _require_unchanged(factory_root, job_id, current, started, *, require_clean=True):
    _, _, adapter, _, environment, head = _prepare_attempt(
        factory_root, job_id, current, require_clean=require_clean
    )
    if (
        head != started["candidate_sha"]
        or adapter.revision_id != started["adapter_revision_id"]
        or _sha256(_canonical(environment)) != started["environment_sha256"]
    ):
        raise FactoryError(
            "HEAD, adapter or environment changed since the accepted baseline; "
            "run a new baseline"
        )


def approve_g0(factory_root, job_id, spec_path, scope_path):
    if scope_path is None:
        raise ConfigurationError("workflow 2 spec approval requires --scope")
    actor = getpass.getuser().strip()
    if not actor:
        raise ConfigurationError("G0 approval requires a local actor")
    spec = _read_input(spec_path, "spec")
    scope = _read_input(scope_path, "scope")
    features = parse_acceptance_criteria(spec)
    parse_scope(scope)

    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        job = JobRecord.model_validate(current["job"])
        _, events = _read_event_log(job_dir / "events.jsonl", job_id)
        if job.state not in {"DRAFT_SPEC", "SPEC_APPROVED"}:
            raise FactoryError("G0 requires DRAFT_SPEC or SPEC_APPROVED with an invalidated G0")
        _, still_valid = _g0_status(events)
        started, completed, accepted = _last_baseline(events)
        if still_valid:
            _require_unchanged(factory_root, job_id, current, started)
            raise FactoryError("G0 is already approved and still valid")
        if accepted is None:
            raise ConfigurationError("the last initial baseline attempt has not been accepted")
        _require_unchanged(factory_root, job_id, current, started)

        g0_id = str(uuid4())
        g0_root = job_dir / "g0"
        if g0_root.is_symlink():
            raise ConfigurationError(f"invalid G0 directory: {g0_root}")
        g0_root.mkdir(exist_ok=True)
        directory = g0_root / g0_id
        directory.mkdir()
        _write_new(directory / "spec.md", spec)
        _write_new(directory / "scope.json", scope)

        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        updated = job.model_copy(
            update={"state": "SPEC_APPROVED", "resume_state": None, "updated_at": timestamp}
        )
        details = {
            "g0_id": g0_id,
            "spec_path": f"g0/{g0_id}/spec.md",
            "spec_sha256": _sha256(spec),
            "scope_path": f"g0/{g0_id}/scope.json",
            "scope_sha256": _sha256(scope),
            "features": features,
            "job_base_sha": accepted["candidate_sha"],
            "environment_sha256": started["environment_sha256"],
            "baseline_attempt_id": accepted["attempt_id"],
            "baseline_report_sha256": accepted["report_sha256"],
            "baseline_disposition": accepted["disposition"],
            "approval_ids": accepted["approval_ids"],
        }
        event = {
            "seq": current["last_event"]["seq"] + 1,
            "ts": timestamp,
            "job_id": job_id,
            "type": "G0_APPROVED",
            "actor": actor,
            "reason": "Specification and scope approved (G0)",
            "data": updated.model_dump(mode="json"),
            **details,
        }
        result = _persist_event(job_dir, event, updated)
        return {**result, "g0": details}


def _current_g0(factory_root, job_id, current, events, *, require_clean=True):
    g0, valid = _g0_status(events)
    if g0 is None or not valid or current["job"]["state"] != "SPEC_APPROVED":
        raise FactoryError("G0 is missing or invalidated by a later baseline attempt")
    started, _, _ = _last_baseline(events)
    _require_unchanged(
        factory_root, job_id, current, started, require_clean=require_clean
    )
    return g0


def require_current_g0(factory_root, job_id):
    """Return the latest G0 event if it is still valid against HEAD and the environment."""
    job_id, job_dir = _job_location(factory_root, job_id)
    factory_root = Path(factory_root).resolve()
    with _job_lock(job_dir):
        current = _read_job_contents(job_dir, job_id)
        _, events = _read_event_log(job_dir / "events.jsonl", job_id)
        return _current_g0(factory_root, job_id, current, events)


def validate_g0_event(job_dir, events, event, event_job, job, workflow_version):
    job_id = job.job_id
    _expect(
        workflow_version == 2
        and job.state in {"DRAFT_SPEC", "SPEC_APPROVED"}
        and job.worktree_status == "attached"
        and set(event) == EVENT_KEYS | G0_FIELDS
        and event_job
        == job.model_copy(
            update={
                "state": "SPEC_APPROVED",
                "resume_state": None,
                "updated_at": event_job.updated_at,
            }
        ),
        job_id,
        "G0 event",
    )
    previous, still_valid = _g0_status(events)
    _expect(
        (previous is None) == (job.state == "DRAFT_SPEC") and not still_valid,
        job_id,
        "G0 order",
    )
    started, completed, accepted = _last_baseline(events)
    g0_id = event["g0_id"]
    _expect(
        accepted is not None
        and completed is not None
        and isinstance(g0_id, str)
        and _uuid(g0_id) is not None
        and str(_uuid(g0_id)) == g0_id
        and all(item["g0_id"] != g0_id for item in events if item["type"] == "G0_APPROVED")
        and event["baseline_attempt_id"] == accepted["attempt_id"]
        and event["baseline_report_sha256"] == accepted["report_sha256"] == completed["report_sha256"]
        and event["baseline_disposition"] == accepted["disposition"]
        and event["approval_ids"] == accepted["approval_ids"]
        and not set(accepted["approval_ids"]) & _invalidated_approvals(events)
        and COMMIT_SHA.fullmatch(str(event["job_base_sha"]))
        and event["job_base_sha"] == accepted["candidate_sha"] == started["candidate_sha"]
        and event["environment_sha256"] == started["environment_sha256"]
        and event["spec_path"] == f"g0/{g0_id}/spec.md"
        and event["scope_path"] == f"g0/{g0_id}/scope.json"
        and all(
            isinstance(event[key], str) and SHA256.fullmatch(event[key])
            for key in ("spec_sha256", "scope_sha256")
        ),
        job_id,
        "G0 binding",
    )
    g0_root = job_dir / "g0"
    _expect(
        not g0_root.is_symlink() and not (g0_root / g0_id).is_symlink(),
        job_id,
        "G0 directory",
    )
    spec = _read_regular(job_dir / event["spec_path"], ConfigurationError)
    scope = _read_regular(job_dir / event["scope_path"], ConfigurationError)
    _expect(
        _sha256(spec) == event["spec_sha256"] and _sha256(scope) == event["scope_sha256"],
        job_id,
        "G0 artifact hash",
    )
    _expect(parse_acceptance_criteria(spec) == event["features"], job_id, "G0 feature mapping")
    parse_scope(scope)
