import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from .gate import _validate_secret_env_vars
from .job import (
    ConfigurationError,
    FactoryConfig,
    FactoryError,
    ProjectConfig,
    _git_root,
    _load_model,
    _replace_with_retry,
    _storage_path,
    _strict_json_object,
)
from .runner import _close_process_tree, _spawn_process, _terminate_process_tree

SHA256 = re.compile(r"[0-9a-f]{64}")
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
DETECTION_HINTS = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "tox.ini",
    "pytest.ini",
    "package.json",
    "Makefile",
    "CMakeLists.txt",
    "tests",
    "test",
    ".github/workflows",
)
ADAPTER_TEMPLATE = (
    "import sys\n"
    "\n"
    'sys.stderr.write("Factory adapter template is not implemented; refusing to report.\\n")\n'
    "sys.exit(2)\n"
)


class CheckConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str
    kind: Literal["build", "test", "other"]
    argv: list[str]
    required: bool
    timeout_seconds: int
    completed_exit_codes: list[int]

    @field_validator("id")
    @classmethod
    def validate_id(cls, value):
        if not SAFE_ID.fullmatch(value):
            raise ValueError("check id must be a safe identifier")
        return value

    @field_validator("argv")
    @classmethod
    def validate_argv(cls, value):
        if not value or any(not part.strip() for part in value):
            raise ValueError("argv must be a non-empty array of non-empty strings")
        return value

    @field_validator("timeout_seconds")
    @classmethod
    def validate_timeout(cls, value):
        if value <= 0:
            raise ValueError("timeout_seconds must be positive")
        return value

    @field_validator("completed_exit_codes")
    @classmethod
    def validate_exit_codes(cls, value):
        if not value:
            raise ValueError("completed_exit_codes must not be empty")
        return value


class EnvironmentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    interpreter: str
    tools: list[str]
    files: list[str]

    @field_validator("interpreter")
    @classmethod
    def validate_interpreter(cls, value):
        if not value.strip():
            raise ValueError("interpreter must not be empty")
        return value

    @field_validator("tools")
    @classmethod
    def validate_tools(cls, value):
        if any(not tool.strip() for tool in value):
            raise ValueError("tools must be non-empty strings")
        return value

    @field_validator("files")
    @classmethod
    def validate_files(cls, value):
        for name in value:
            path = PurePosixPath(name)
            if (
                not name
                or "\\" in name
                or ":" in name
                or path.is_absolute()
                or any(part in ("", ".", "..") for part in path.parts)
                or len(path.parts) == 0
            ):
                raise ValueError(f"unsafe identity file path: {name}")
        if len(set(value)) != len(value):
            raise ValueError("identity files must be unique")
        return value


class DiscoveryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mechanism: str

    @field_validator("mechanism")
    @classmethod
    def validate_mechanism(cls, value):
        if not value.strip():
            raise ValueError("test discovery mechanism must be described")
        return value


class AdapterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    checks: list[CheckConfig]
    test_discovery: DiscoveryConfig
    fast_regression_check_ids: list[str]
    environment: EnvironmentConfig

    @model_validator(mode="after")
    def validate_checks(self):
        ids = [check.id for check in self.checks]
        if len(set(ids)) != len(ids):
            raise ValueError("check ids must be unique")
        if not any(check.kind == "test" for check in self.checks):
            raise ValueError("at least one test check is required")
        unknown = set(self.fast_regression_check_ids) - set(ids)
        if unknown or len(set(self.fast_regression_check_ids)) != len(
            self.fast_regression_check_ids
        ):
            raise ValueError("fast regression checks must be unique declared checks")
        return self


class ProjectIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    key: str
    root: str
    name: str


class AdapterReference(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    file: Literal["adapter.py"]
    sha256: str


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[2]
    project: ProjectIdentity
    adapter: AdapterReference
    config: dict
    detected: list[str]


class ProjectRecord(ProjectIdentity):
    schema_version: Literal[2]


class ApprovalRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[2]
    approval_id: str
    revision_id: str
    project_key: str
    project_root: str
    project_name: str
    adapter_sha256: str
    config_sha256: str
    actor: str
    approved_at: str


@dataclass(frozen=True)
class ApprovedAdapter:
    revision_id: str
    path: Path
    adapter_path: Path
    adapter_sha256: str
    config_sha256: str
    config: AdapterConfig


@dataclass(frozen=True)
class AdapterRun:
    revision_id: str
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    error: str | None


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(content):
    return hashlib.sha256(content).hexdigest()


def _read_regular(path, error_type=FactoryError):
    if path.is_symlink() or not path.is_file():
        raise error_type(f"not a regular file: {path}")
    try:
        return path.read_bytes()
    except OSError as error:
        raise error_type(f"cannot read {path}: {error}") from error


def _parse_json(content, error_type, label):
    try:
        return json.loads(content.decode("utf-8"), object_pairs_hook=_strict_json_object)
    except (UnicodeDecodeError, ValueError) as error:
        raise error_type(f"invalid {label}: {error}") from error


def _project_identity(project_path):
    try:
        root = Path(project_path).resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise ConfigurationError(f"invalid project path: {project_path}") from error
    root = _git_root(root)
    config = _load_model(root / ".factory" / "project.json", ProjectConfig)
    key = _sha256(os.path.normcase(str(root)).encode("utf-8"))
    return ProjectIdentity(key=key, root=str(root), name=config.project)


def _project_dir(factory_root, key):
    config = _load_model(factory_root / "config.json", FactoryConfig)
    projects_root = _storage_path(factory_root, config.projects_dir)
    if projects_root.is_symlink():
        raise ConfigurationError(f"invalid projects directory: {projects_root}")
    return projects_root / key


def _write_new(path, content):
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _ensure_project_record(project_dir, identity):
    record_path = project_dir / "project.json"
    expected = ProjectRecord(schema_version=2, **identity.model_dump())
    if not record_path.exists():
        project_dir.mkdir(parents=True, exist_ok=True)
        try:
            _write_new(record_path, _canonical(expected.model_dump()))
        except FileExistsError:
            pass
    _verify_project_record(project_dir, identity)


def _verify_project_record(project_dir, identity):
    content = _read_regular(project_dir / "project.json")
    try:
        record = ProjectRecord.model_validate(
            _parse_json(content, FactoryError, "project identity")
        )
    except ValidationError as error:
        raise FactoryError(f"invalid project identity record: {error}") from error
    if record.model_dump(exclude={"schema_version"}) != identity.model_dump():
        raise FactoryError("approved project identity does not match this project")


def propose_project_checks(factory_root, project_path):
    factory_root = Path(factory_root).resolve()
    identity = _project_identity(project_path)
    project_dir = _project_dir(factory_root, identity.key)
    proposal_dir = project_dir / "proposals" / str(uuid4())
    proposal_dir.mkdir(parents=True)
    adapter_bytes = ADAPTER_TEMPLATE.encode("utf-8")
    root = Path(identity.root)
    detected = [hint for hint in DETECTION_HINTS if (root / hint).exists()]
    proposal = Proposal(
        schema_version=2,
        project=identity,
        adapter=AdapterReference(file="adapter.py", sha256=_sha256(adapter_bytes)),
        config={"checks": []},
        detected=detected,
    )
    _write_new(proposal_dir / "adapter.py", adapter_bytes)
    _write_new(
        proposal_dir / "proposal.json",
        json.dumps(proposal.model_dump(), indent=2, sort_keys=True).encode("utf-8"),
    )
    return {
        "project_key": identity.key,
        "proposal_path": str(proposal_dir / "proposal.json"),
        "adapter_sha256": proposal.adapter.sha256,
        "detected": detected,
    }


def _load_proposal(proposal_path, identity):
    path = Path(proposal_path)
    content = _read_regular(path, ConfigurationError)
    try:
        proposal = Proposal.model_validate(
            _parse_json(content, ConfigurationError, "proposal")
        )
        config = AdapterConfig.model_validate(proposal.config)
    except ValidationError as error:
        raise ConfigurationError(f"invalid proposal {path}: {error}") from error
    if proposal.project != identity:
        raise ConfigurationError("proposal project identity does not match")
    adapter_bytes = _read_regular(path.parent / proposal.adapter.file, ConfigurationError)
    if not adapter_bytes.strip() or _sha256(adapter_bytes) != proposal.adapter.sha256:
        raise ConfigurationError("adapter bytes do not match the reviewed hash")
    return adapter_bytes, config


def _revision_id(key, adapter_sha256, config_sha256):
    return _sha256(
        _canonical(
            {
                "project_key": key,
                "adapter_sha256": adapter_sha256,
                "config_sha256": config_sha256,
            }
        )
    )


def _load_revision(project_dir, identity, revision_id):
    if not SHA256.fullmatch(revision_id):
        raise ConfigurationError("invalid adapter revision ID")
    revision_dir = project_dir / "revisions" / revision_id
    if not (project_dir / "project.json").exists() or not revision_dir.is_dir():
        raise ConfigurationError("no approved adapter revision for this project")
    _verify_project_record(project_dir, identity)
    if revision_dir.is_symlink():
        raise FactoryError("adapter revision must not be a symlink")
    adapter_bytes = _read_regular(revision_dir / "adapter.py")
    config_bytes = _read_regular(revision_dir / "config.json")
    try:
        approval = ApprovalRecord.model_validate(
            _parse_json(
                _read_regular(revision_dir / "approval.json"), FactoryError, "approval"
            )
        )
        config = AdapterConfig.model_validate(
            _parse_json(config_bytes, FactoryError, "adapter config")
        )
    except ValidationError as error:
        raise FactoryError(f"invalid approved adapter record: {error}") from error
    adapter_sha256 = _sha256(adapter_bytes)
    config_sha256 = _sha256(config_bytes)
    if (
        approval.revision_id != revision_id
        or approval.project_key != identity.key
        or approval.project_root != identity.root
        or approval.project_name != identity.name
        or approval.adapter_sha256 != adapter_sha256
        or approval.config_sha256 != config_sha256
        or _canonical(config.model_dump()) != config_bytes
        or _revision_id(identity.key, adapter_sha256, config_sha256) != revision_id
    ):
        raise FactoryError("approved adapter revision does not match its approval")
    return ApprovedAdapter(
        revision_id,
        revision_dir,
        revision_dir / "adapter.py",
        adapter_sha256,
        config_sha256,
        config,
    )


def approve_project_checks(factory_root, project_path, proposal_path, approved):
    if not approved:
        raise ConfigurationError("adapter approval requires explicit --approve")
    factory_root = Path(factory_root).resolve()
    identity = _project_identity(project_path)
    adapter_bytes, config = _load_proposal(proposal_path, identity)
    config_bytes = _canonical(config.model_dump())
    adapter_sha256 = _sha256(adapter_bytes)
    config_sha256 = _sha256(config_bytes)
    revision_id = _revision_id(identity.key, adapter_sha256, config_sha256)
    project_dir = _project_dir(factory_root, identity.key)
    _ensure_project_record(project_dir, identity)
    revisions = project_dir / "revisions"
    revision_dir = revisions / revision_id
    if not revision_dir.exists():
        revisions.mkdir(exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=revisions, prefix=".staging-"))
        approval = ApprovalRecord(
            schema_version=2,
            approval_id=str(uuid4()),
            revision_id=revision_id,
            project_key=identity.key,
            project_root=identity.root,
            project_name=identity.name,
            adapter_sha256=adapter_sha256,
            config_sha256=config_sha256,
            actor=getpass.getuser(),
            approved_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        )
        _write_new(staging / "adapter.py", adapter_bytes)
        _write_new(staging / "config.json", config_bytes)
        _write_new(
            staging / "approval.json",
            json.dumps(approval.model_dump(), indent=2, sort_keys=True).encode("utf-8"),
        )
        try:
            os.rename(staging, revision_dir)
        except OSError:
            if not revision_dir.exists():
                raise
    _load_revision(project_dir, identity, revision_id)
    active = project_dir / "active.json"
    temporary = project_dir / f".active-{uuid4()}.tmp"
    _write_new(temporary, _canonical({"revision_id": revision_id}))
    _replace_with_retry(temporary, active)
    return {
        "project_key": identity.key,
        "revision_id": revision_id,
        "revision_path": str(revision_dir),
        "adapter_sha256": adapter_sha256,
        "config_sha256": config_sha256,
    }


def _active_revision_id(project_dir):
    active = project_dir / "active.json"
    if not active.exists():
        raise ConfigurationError("no approved adapter for this project")
    data = _parse_json(_read_regular(active), FactoryError, "active adapter")
    revision_id = data.get("revision_id") if isinstance(data, dict) else None
    if not isinstance(revision_id, str):
        raise FactoryError("invalid active adapter record")
    return revision_id


def load_approved_adapter(factory_root, project_path, revision_id=None):
    factory_root = Path(factory_root).resolve()
    identity = _project_identity(project_path)
    project_dir = _project_dir(factory_root, identity.key)
    if revision_id is None:
        if not project_dir.is_dir():
            raise ConfigurationError("no approved adapter for this project")
        revision_id = _active_revision_id(project_dir)
    return _load_revision(project_dir, identity, revision_id)


def run_approved_adapter(factory_root, project_path, arguments, cwd, revision_id=None):
    factory_root = Path(factory_root).resolve()
    config = _load_model(factory_root / "config.json", FactoryConfig)
    secret_names = _validate_secret_env_vars(config)
    approved = load_approved_adapter(factory_root, project_path, revision_id)
    cwd = Path(cwd)
    if not cwd.is_dir():
        raise ConfigurationError(f"adapter working directory is not a directory: {cwd}")
    environment = os.environ.copy()
    for name in secret_names:
        environment.pop(name, None)

    error = None
    exit_code = None
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = None
        try:
            process = _spawn_process(
                [sys.executable, str(approved.adapter_path), *arguments],
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                shell=False,
                env=environment,
            )
        except OSError as launch_error:
            error = f"cannot start adapter: {launch_error}"
        if process is not None:
            try:
                exit_code = process.wait(timeout=config.gate.timeout_seconds)
            except subprocess.TimeoutExpired:
                error = f"adapter timed out after {config.gate.timeout_seconds}s"
                try:
                    _terminate_process_tree(process)
                except (OSError, subprocess.SubprocessError) as termination_error:
                    error += f"; cannot terminate process tree: {termination_error}"
                    _close_process_tree(process)
                    process.kill()
                exit_code = process.wait()
            except (KeyboardInterrupt, SystemExit):
                _terminate_process_tree(process)
                process.wait()
                raise
            finally:
                _close_process_tree(process)
        stdout.seek(0)
        stderr.seek(0)
        stdout_data = stdout.read()
        stderr_data = stderr.read()

    if error is None:
        after = load_approved_adapter(factory_root, project_path, approved.revision_id)
        if (after.adapter_sha256, after.config_sha256) != (
            approved.adapter_sha256,
            approved.config_sha256,
        ):
            raise FactoryError("approved adapter changed during execution")
    return AdapterRun(approved.revision_id, exit_code, stdout_data, stderr_data, error)
