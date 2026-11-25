# Chapters 5 and 6 - Implementation progress

- **Contract:** [Approved baseline, Test Author, and feature validation contract](./chapter-05-06-test-author-validation.md).
- **Branch:** `feat/baseline-feature-validation`.
- **Scope:** Slices 1-5 only; the remaining workflow is not implemented.

## Slice 5 - G0 and acceptance criteria

- `factory job prepare JOB_ID --stage spec --path SPEC --scope SCOPE --approve` now implements
  v2 G0 (`factory/g0.py::approve_g0`, dispatched from `register_spec` by workflow version).
  Missing `--approve` or `--scope` and malformed spec/scope exit 2; a missing accepted baseline
  exits 2; a stale HEAD/adapter/environment or an already valid G0 exits 1. M1 jobs keep the old
  flow and reject `--scope`. The temporary v2 fail-closed guard in `register_spec` and replay
  is gone; replay now rejects any v2 `JOB_STATE_CHANGED` except to `NEEDS_HUMAN`/`FAILED`, so
  `SPEC_APPROVED` is reachable only through `G0_APPROVED`, and v2 `prepare --stage tests` is
  refused until slices 6+ (otherwise the M1 registration path would be reachable from v2).
- Spec: exactly one `## Acceptance Criteria` section (ends at the next `## `); `### <feature-id>`
  headings (`[A-Za-z0-9][A-Za-z0-9._-]*`, unique) and single-line `- AC-NNN: text` bullets
  (`AC-[0-9]{3,}`, unique in the job). Any other non-blank line, bullet before a feature, empty
  feature/section, invalid UTF-8 is rejected. Scope: strict JSON, exactly `schema_version: 2`,
  non-empty `allowed_paths` and `test_paths` validated with the existing safe-glob rules
  (`gate._normalize_patterns`). Checking candidate test paths against both lists is slice 6.
- Approval requires: last `BASELINE_STARTED` attempt is `BASELINE_ACCEPTED` (PASS or
  PASS_WITH_EXCEPTION, no invalidated approvals), clean worktree, HEAD == accepted `candidate_sha`,
  approved adapter revision and environment hash equal to that attempt (`_prepare_attempt`,
  repeated at approval time). G0 does not run the adapter and does **not** start Test Author.
- Storage: immutable copies of the exact input bytes in `jobs/<id>/g0/<g0-uuid>/spec.md` and
  `scope.json` (the legacy `spec.md` in the job root is not used for v2). The directory is
  created only after every check passed; an orphan directory after a crash is harmless.
- Event `G0_APPROVED` (single atomic event; `data` = job in `SPEC_APPROVED`, so there is no
  separate state-change event): `g0_id`, `spec_path`, `spec_sha256`, `scope_path`,
  `scope_sha256`, `features` (`[{id, acceptance_criteria[]}]`, recomputed from the stored spec in
  replay), `job_base_sha` (= accepted `candidate_sha`; not added to `JobRecord`, to keep M1
  snapshots unchanged), `environment_sha256`, `baseline_attempt_id`, `baseline_report_sha256`,
  `baseline_disposition`, `approval_ids`; actor = local user. Replay verifies the baseline
  binding, order (first G0 from `DRAFT_SPEC`; another only from `SPEC_APPROVED` after the previous
  one was invalidated), artifact hashes and spec/scope re-parse.
- Invalidation is **derived**, no new event type: a G0 is valid only while its baseline attempt
  is still the *last* baseline attempt (any later attempt, even a failed or interrupted one,
  invalidates it - stricter than "accepted baseline changes"). `baseline run` and
  `approve-exception` are now allowed in `SPEC_APPROVED` for that purpose. HEAD/adapter/
  environment drift is checked at command time: `factory.g0.require_current_g0(factory_root,
  job_id)` returns the valid G0 or raises `FactoryError`; slice 6 must call it before launching
  Test Author. A fresh G0 needs a new accepted baseline whenever HEAD/environment changed.
- Tests (`tests/test_baseline.py`, 15 new): G0 blocked without/with failed baseline; flags;
  pinned artifacts and event after PASS, no adapter run and no Test Author event; PASS_WITH_EXCEPTION;
  13 invalid-spec and 11 invalid-scope cases; stale after HEAD / adapter change; new baseline ->
  fresh G0 with both G0 events preserved; failed re-baseline keeps G0 unusable; replay tamper
  (event fields, artifacts, duplicate G0, G0 before acceptance); v2 test registration refused; M1
  unchanged. Two v2 tests in `tests/test_job_create.py` now pass a valid spec/scope.
- **RED:** the new tests failed first (`--scope` unknown, exit 2; 8 failures, 2 errors).
  **GREEN:** `tests/test_baseline.py` 33 tests OK; `test_job_create.py` 65 tests OK after
  adjusting the two v2 fixtures. Full `discover -s tests`: 181 tests, 1 skip (WinError 1314), 1283 s,
  one failure (my stale-G0 test expected exit 1 for a failed re-baseline; the order of the
  "still valid"/"changed" checks was also corrected so a valid-but-stale G0 reports the drift);
  after that fix `tests/test_baseline.py` was rerun (33 OK) - the whole suite was not rerun.
  `compileall` and `git -c core.whitespace=cr-at-eol diff --check` passed.
- **Limits:** approval actor is a local user name; HEAD/environment staleness is not persisted as
  an event (only derived at command time); `job_base_sha` exists only in the G0 event; a
  `--scope` file inside the target worktree is accepted (the stored copy is authoritative);
  acceptance criteria being automatable is not machine-checkable. No real agent was run.

## Slice 4 - Exceptions

- `factory job baseline approve-exception JOB_ID --attempt ID --test TEST_ID --reason TEXT
  --approve` (`factory/baseline.py::approve_exception`). Missing `--approve`, empty reason or
  empty local actor (`getpass.getuser()`) exits 2; any other refusal exits 1 and writes no event.
- Eligible only for the **latest** attempt that is a *clean* FAIL: verdict FAIL, no diagnostics,
  complete discovery, every test PASS or ASSERTION_FAILURE (ERROR/SKIPPED/NOT_EXECUTED block),
  every failing required check is a test-kind check with `runner_completed` true and at least one
  attributed assertion failure (build/other required failures block). Stricter than the contract
  text: a mixed attempt is refused at approval time, not only at acceptance.
- Preflight reuses `_prepare_attempt`: clean worktree, approved adapter revision, HEAD,
  environment hash and adapter revision must still equal the attempt's `BASELINE_STARTED`.
- `EXCEPTION_APPROVED` (top-level fields, job data unchanged): `approval_id`, `attempt_id`,
  `report_sha256`, `candidate_sha`, `environment_sha256`, `test_id`, `category`, `fingerprint`
  `{version: 1, sha256, evidence, normalized_evidence}`. The human reason is the event `reason`,
  the local actor the event `actor`, the timestamp the event `ts`. Fingerprint v1: CRLF/CR -> LF,
  then exact `job.worktree_path` -> `<WORKTREE>`, UTF-8 SHA-256 (recomputed on replay).
- When every failing test of the attempt has its own approval, the same command appends
  `BASELINE_ACCEPTED` with `disposition: PASS_WITH_EXCEPTION` and `approval_ids` (event order).
  Output is under `exception` (exit 0); the attempt and its report stay `FAIL`.
- `EXCEPTION_INVALIDATED` (`approval_id`, `observed_attempt_id`, `observed_report_sha256`,
  `test_id`) is appended by `run_baseline` after a later attempt without diagnostics observes
  that test as PASS, before any `BASELINE_ACCEPTED`. An approval bound to a superseded attempt is
  otherwise simply unusable (acceptance requires the approval's attempt to be the accepted one).
- Replay (`validate_baseline_event`) validates both new events and the extended
  `BASELINE_ACCEPTED` (PASS needs no approvals; PASS_WITH_EXCEPTION needs approvals covering
  exactly the failing tests, a clean report, FAIL completion).
- Slice 3 reports gain `runner_completed` per check (exit code in the approved
  `completed_exit_codes`); a report without it is never eligible.
- **Not implemented / decisions to revisit:** `--observed-attempt` (Gate recurrence, slice 9) is
  not accepted; each baseline attempt is an independent baseline, so a fresh approval after a
  new attempt needs no observed attempt. Current-HEAD/environment comparison against the accepted
  candidate is a command-time check; slice 5 (G0) must repeat it. Approval records are local
  journal events (actor is not authenticated).
- **Verification:** RED = missing command (14 of 18 tests failing in `tests/test_baseline.py`).
  GREEN: 18 tests (9 new: approval + fingerprint, per-test approval, refusals, input checks,
  HEAD/worktree change, replay tamper, PASS invalidation, fresh approval, M1). Full
  `uv run --python 3.14 python -m unittest discover -s tests`: 166 tests OK, 1 skip (WinError 1314),
  938 s; `compileall` and `git -c core.whitespace=cr-at-eol diff --check` passed. No real agent.

## Slice 3 - Baseline (PASS only)

- `factory/baseline.py`, `factory job baseline run JOB_ID`, and automatic start after a v2
  `worktree attach`. Preflight (approved adapter, environment capture, HEAD, clean worktree)
  failure writes no events and runs no adapter; on attach the job stays `DRAFT_SPEC` with
  `baseline.status: NOT_STARTED`, explicit `baseline run` exits 2 (unapproved) or 1.
- Attempt artifacts in `jobs/<id>/gate/<attempt>/`: canonical `request.json` and
  `environment.json` (replay requires exact canonical bytes), `checks.stdout.txt`,
  `checks.stderr.txt`, `gate-report.json` (SHA-256 recorded in the event).
- Events `BASELINE_STARTED`, `BASELINE_COMPLETED`, `BASELINE_ACCEPTED` (job record unchanged),
  validated in replay (artifact hashes, last-attempt binding, v2 + `DRAFT_SPEC` only). Unfinished
  `STARTED` means interrupted, never success. `ACCEPTED` only for PASS (`disposition: PASS`,
  `approval_ids: []`).
- PASS = valid report, no diagnostics, all required checks PASS, all tests PASS (SKIPPED and
  NOT_EXECUTED fail). Zero tests with complete discovery is an explicit PASS (`test_count: 0`).
  Build/test failures are FAIL without diagnostics; integrity/infrastructure problems (timeout,
  non-zero adapter exit, invalid/foreign/incomplete report, HEAD or worktree mutation, environment
  change) are FAIL with `diagnostics`. Report extends the contract example with `log_sha256`,
  `discovery`, `diagnostics`, `adapter`.
- **Assumption (not explicit in the contract):** environment identity queries `<exe> --version`
  for declared tools. The adapter still runs via `sys.executable`, not the declared interpreter.
- **Limits:** exceptions / PASS_WITH_EXCEPTION (slice 4), v2 G0 (still fail-closed, slice 5),
  recovery of a valid report without events, PASS COMPLETED without ACCEPTED (needs a new
  explicit attempt). Ignored or transient writes are undetectable.
- **Verification:** RED = `job baseline` missing (19 failures, 3 errors). GREEN: 9 tests in
  `tests/test_baseline.py` (one fixture fix: CRLF README hash). Full
  `discover -s tests`: 157 tests OK, 1 skip (WinError 1314), 744 s; compileall and
  `diff --check` passed. No real agent.

## Slice 2 - Approved adapter

- New `factory/adapter.py` and CLI `factory project checks propose|approve` (contract section 9).
  Approved material lives under `<factory>/projects/<project_key>/` (new `projects_dir`
  config default `projects`, git-ignored), never in the target repository.
- Project key is SHA-256 of the normcased canonical Git root; `project.json` records key, root and
  name and is re-verified on every use, so a same-named or copied identity blocks execution.
- `propose` only checks file/directory existence for informational hints and writes a draft
  (`proposal.json` plus `adapter.py`) with no commands; the draft adapter template fails closed
  and the draft cannot be approved until a human supplies checks, discovery mechanism, fast
  regression IDs and environment identity inputs.
- `approve --approve` validates the strict config (argument arrays, safe IDs, relative identity
  files, positive timeouts, native completed exit codes), requires the reviewed adapter hash in
  the proposal to match its bytes and the proposal identity to match `--project`, then writes an
  immutable content-addressed revision (`adapter.py`, canonical `config.json`, `approval.json`
  with actor/time) and an `active.json` pointer.
- `run_approved_adapter` re-verifies project identity, revision hashes and approval before and
  after execution, runs `python adapter.py ...` with `shell=False`, timeout, process-tree
  termination and secret-variable removal. Unapproved/changed bytes raise before launch.
- Not yet implemented: request/report v2, environment identity capture, job binding, baseline
  run. Residual risk: approval records are local files; hashes detect byte changes, not a
  coordinated rewrite of a revision's own record.
- Verification: RED was the missing `factory.adapter` module; GREEN with 8 new tests in
  `tests/test_project_checks.py`. Full `uv run --python 3.14 python -m unittest discover -s tests`:
  148 tests, OK, 1 skip (WinError 1314 symlink permission), 758 s. `compileall` and
  `git -c core.whitespace=cr-at-eol diff --check` passed. No real agent was run.

## Slice 1 - Workflow version and pre-G0 attachment

- New jobs record `workflow_version: 2` in `JOB_CREATED`; missing version selects historical M1.
  Replay rejects unsupported or malformed versions, and v2 permits worktree attachment in
  `DRAFT_SPEC`.
- G0 is deliberately blocked for v2, including replay of an M1-style approval (superseded by
  slice 5: the guard was replaced by accepted-baseline validation). This temporary
  guard must be replaced with validation of an accepted baseline in the later G0/baseline slices;
  attachment does not yet execute an initial baseline.
- Historical M1 test fixtures remove the version from their initial event only in test setup.
  Test Git fixtures use local clone/fetch instead of push; Gate CLI fixtures still merge locally
  inside the temporary repository.
- **RED/GREEN from the prior chat:** the new-workflow attach test initially failed due to the
  missing version, then passed after implementation. The prior focused four-test command passed.
- **Additional focused verification:** the seven version, recovery, fail-closed replay, and M1
  CLI tests passed after the final replay adjustment with `uv run --python 3.14 python -m unittest`
  and these `tests.test_job_create.JobCreateCliTests` selectors:
  `test_new_workflow_attaches_before_g0_and_blocks_spec_without_baseline`,
  `test_status_rejects_unknown_workflow_versions_without_rewriting_artifacts`,
  `test_new_workflow_repairs_interrupted_pre_g0_attach`,
  `test_v2_replay_rejects_legacy_spec_approval_without_baseline`,
  `test_prepare_approved_spec_records_hash_and_advances_state`,
  `test_worktree_attach_uses_existing_approved_local_branch`, and
  `test_worktree_attach_requires_approved_spec`. An initial run had two fixture errors because
  Git required an explicit bare `--git-dir`; both passed after correcting the fixture.
- **Additional checks:** `uv run --python 3.14 python -m compileall -q factory tests` and
  `git -c core.whitespace=cr-at-eol diff --check` passed.
- **Full regression:** `uv run --python 3.14 python -m unittest discover -s tests -v` completed
  140 tests in 781.555 seconds: 139 passed, one skipped because Windows denied symlink creation
  (WinError 1314). A subsequent focused M1 replay check verifies journal, snapshot and spec bytes
  remain unchanged. The full run preceded the final M1 replay adjustment and additional
  assertions; the seven focused tests above were rerun afterwards.
- **Limits:** No approved adapter, baseline, exception handling, v2 G0, Test Author, checkpoint,
  or v2 Gate has been implemented or verified. No real agent was run.
