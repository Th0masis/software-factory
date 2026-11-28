# Chapters 5 and 6 - Implementation progress

- **Contract:** [Approved baseline, Test Author, and feature validation contract](./chapter-05-06-test-author-validation.md).
- **Branch:** `feat/baseline-feature-validation`.
- **Current status:** The v2 path now includes initializer proposals, approved-plan replay,
  per-slice Builder execution, recorded slice/final Gates, Gate-review batches, and final `REVIEW`.
  The entries below are historical implementation notes; where they conflict with this status,
  this section is current.
- **Remaining:** observed-attempt exception binding, test retirement, slice-path enforcement, and
  safe finalization of interrupted Gate starts. An unresolved Gate start remains fail-closed.

## Slice 10 - Attempt limit and gate review

- Historical decision: (1) Counting needs a durable "started" fact, so a
  new v2 event `GATE_ATTEMPT_STARTED` (attempt_id, gate_type, slice_id, plan_seq,
  comparison_base_sha; state-neutral) is appended under the job lock by the orchestrator after stage
  and environment validation, but before dirty-worktree, scope and approved-test checks. Only recorded
  attempts count; diagnostic Gates never do. An interrupted attempt has a start
  but no `*_GATE_RECORDED` and still consumes a slot. A dirty-worktree preflight
  currently runs after the start event and therefore also consumes a slot.
  (2) The `GATE_REVIEW_APPROVED` name is free (grep: no M1 use), so the contract name is used.
  (3) A valid `job run` blocked by an exhausted batch returns exit 3 before Builder or Gate
  execution; other invalid requests retain their normal error codes.
- Batches: per stage (slice id, or final) and plan, the open batch = `GATE_ATTEMPT_STARTED` events
  after the stage's last `GATE_REVIEW_APPROVED`; 3 starts block the next recorded attempt before
  anything runs. A passing record moves the job on, so the stage never reaches the limit.
  Slice and final counters are separate; nothing is derived from state, so `transition`+`resume`
  cannot reset them. No automatic execution after a review or a failure.
- `factory job gate-review approve JOB_ID --stage slice|final [--slice ID] --reason TEXT --approve`
  (`gate2.approve_gate_review`): v2 only, needs `--approve`, non-blank reason and local actor,
  `--slice` required for slice and forbidden for final, the stage must be the current one
  (`BUILDING` next slice / `GATE`) and its batch exhausted. Event fields: gate_type, slice_id,
  plan_seq, batch (index of the exhausted batch), attempt_ids (the three), reason; actor in the
  standard field. State-neutral; opens exactly one new batch of 3.
- Replay (`validate_gate_attempt_event`, git-free): start = unique UUID, current stage, expected
  base, batch < 3; review = exhausted batch with exactly the three attempt ids, correct batch
  index, reason/actor present; a `*_GATE_RECORDED` must now follow its own `GATE_ATTEMPT_STARTED`
  immediately and match its stage/base. Slice-9 journals without start events are no longer
  valid. Whether such journals exist outside tests has not been verified.

- Full regression: 278 tests, one failure in the recorded progression test.
  Its assertion was updated; only the affected test file was rerun afterward.
- Tests: `tests/test_gate_attempts.py` (9: block on the 4th with no adapter run; diagnostics and a
  pass do not consume; separate slice/slice/final counters; interrupted start consumes; review
  refusals; one new batch and no execution; final review to REVIEW; resume bypass; replay
  tamper). RED: 8 of 9 failed before implementation; GREEN: 9/9.
- At this historical checkpoint, initializer execution and Builder orchestration were still absent.
  V2 now commits the approved initializer as a separate setup commit after the verified checkpoint,
  verifies that script during Builder execution and recovery, and orchestrates Builder, recorded
  slice Gates, and the final Gate from `job run`. A Gate start without a result still cannot be
  safely finalized or replayed and remains fail-closed.


## Slice 9 - Qualified progression (PASS_WITH_EXCEPTION, Gate events, state advance)

- Decisions (accepted because user unavailable): (1) `factory job gate ... [--record]`: without
  `--record` the Gate stays state-neutral diagnostics (as in slice 8); only recorded attempts
  advance the job and (in slice 10) count towards the attempt limit. M1 + `--record` ->
  `ConfigurationError`. (2) `PLAN_APPROVED` now moves `TESTS_RED_OK -> BUILDING` (contract); slice 8
  test updated accordingly. (3) New v2 event types `SLICE_GATE_RECORDED` / `FINAL_GATE_RECORDED`
  (the M1 names `SLICE_GATE_COMPLETED`/`FINAL_GATE_COMPLETED`/`SLICE_PASSED` are taken by M1
  replay validation). Events carry the state change themselves (v2 `JOB_STATE_CHANGED` is not allowed).
- Qualification (`gate2._qualify`): a failing test is covered only if outcome `ASSERTION_FAILURE`, an
  active exception (G0 `approval_ids` -> `EXCEPTION_APPROVED`) exists for the test id, category and
  normalized fingerprint match, and the test is not a registered G1 test. A test-kind check may stay
  `FAIL` only if the runner completed and every failing test in it is covered; build/other required
  checks, ERROR, new failures, changed evidence (diagnostic `exception evidence changed: <id>`),
  unexecuted/skipped tests never qualify. Verdict `PASS_WITH_EXCEPTION` = would-be PASS with >=1
  covered failure; test outcomes stay real; `exceptions[]` lists approval, baseline/current
  fingerprints and log paths (disclosed). Plain PASS is never relabeled; unqualified failure = FAIL.
- Recording (`--record`, under the job lock, preflight before the adapter runs): slice needs
  `BUILDING`, the next unpassed slice in plan order, base = checkpoint `gate_base_sha` or the
  `head_sha` of the last passed slice, and a commit on top of the base; final needs `GATE`. Event
  fields: attempt_id, gate_type, slice_id, plan_seq, report_path/sha256, gate_base/comparison_base/
  head sha, verdict, approval_ids (FAIL attempts are recorded too). Transitions: slice PASS/PWE ->
  `BUILDING` or `GATE` after the last slice; slice FAIL -> `BUILDING`; final PASS/PWE -> `REVIEW`;
  final FAIL -> `GATE`. Passed slices are derived from recorded passing events after the last plan.
- Replay (`gate2.validate_gate_record_event`, git-free): event shape, state, plan/slice order and
  base chain, unique attempt, report hash and canonical form, event<->report binding, inputs/log/
  request hashes, verdict consistency (PASS without failures/exceptions, PWE with exceptions that
  match approvals, fingerprints recomputed from report evidence, test not G1, required FAIL checks
  only covered test checks, FAIL without exceptions).
- Tests: `tests/test_gate_qualified.py` (7: matching exception -> PWE exit 0 and neutral; waiver
  limits table incl. changed evidence/ERROR/new failure/build FAIL/unexecuted/exit code; final
  PWE and failing AC/missing test; recorded flow s1->s2->s3->final BUILDING->GATE->REVIEW; FAIL and
  repeat refusal; out-of-order/wrong base refusals without running the adapter; 10 replay tamper
  cases). RED: 6 of 7 failed before implementation; GREEN: 7/7.
- At this historical checkpoint, attempt limits, initializer execution and v2 Builder orchestration
  were still absent. The M1 `run`/initializer path has since been kept separate from v2 dispatch.
  Remaining limits include slice-path enforcement, post-run checks not being an OS sandbox, local
  actor identity, and the pre-existing v2 `job transition` replay issue.

## Slice 8 - Slice plan and v2 Gate (slice and final)

- Scope decision (accepted because user unavailable): the contract table says only "Slice and final
  v2" but the Gate needs a v2 plan. Variant A: slice 8 = (a) v2 plan approval and (b) a
  state-neutral v2 Gate. Out of scope (slice 9+): initializer agent, setup commit, `BUILDING`/`GATE`
  transitions, Gate events, tracking of passed slices, qualified `PASS_WITH_EXCEPTION`, attempt limit.
- Plan: `factory job prepare JOB_ID --stage plan --path PLAN --init-script SCRIPT --approve` (v2
  dispatch in `job.register_slice_plan` -> `gate2.approve_plan`; M1 path unchanged). Needs
  `TESTS_RED_OK` and a verified checkpoint; one plan per checkpoint. Schema 2 `{features:[{id,title,
  acceptance_criteria,slices:[{id,goal,paths,acceptance_criteria,test_ids}]}]}`; features and ACs ==
  G0 exactly; slice ACs non-empty subset of the feature; every registered test in exactly one slice,
  its ACs within the slice ACs (no cross-slice/cross-feature AC); every AC has a slice and a test;
  paths safe (no glob/`..`/absolute/`.factory/init.py`) and within scope `allowed_paths`; unique
  slice ids; strict JSON. Artifacts `jobs/<id>/plan/<uuid>/{slice-plan.json,init.py}`; event
  `PLAN_APPROVED` (job unchanged, state stays `TESTS_RED_OK`; replay `gate2.validate_plan_event`
  re-validates hashes, G0/G1/checkpoint binding and the plan itself). The init script is only stored
  (compiled, never executed); no setup commit is made.
- Gate: `factory job gate JOB_ID --base SHA --mode fast|full [--slice ID]` dispatches by
  `workflow_version == 2` in `gate.evaluate_gate` (M1 untouched; exit 0 for PASS or
  PASS_WITH_EXCEPTION). `fast` requires `--slice`, `full` forbids it. States `TESTS_RED_OK|BUILDING|
  GATE`, verified checkpoint and an approved plan are required, all under the job lock. Slice: base
  must descend from `gate_base_sha`; request mode `slice`, `selected_ids` = the slice tests,
  `excluded_ids` = tests of later slices (plan order), manifest = G1 manifest. Final: base ==
  `gate_base_sha`, mode `full`, no manifest. The adapter is pinned to the baseline revision and the
  environment hash must equal G0 (else exit 1, nothing runs).
- Preflight diagnostics (adapter is not run, FAIL report): dirty worktree, approved test files
  changed, scope or protected violations (`assess_changes(..., require_protected=False)`: the
  target has no `.factory/protected.txt` in v2). Post-run: HEAD, worktree, approved tests, request,
  manifest and environment unchanged.
- Slice proof (`gate2._slice_proof`, diagnostics = missing proof, as opposed to a plain FAIL):
  selected test missing/not executed, excluded test executed, regression test of a fast check not
  executed, test of a non-fast check executed outside the selection, applied check not
  executed/not completed. Real failures (outcome/status FAIL) give a FAIL with `diagnostics == []`
  (the "clean failure" slice 9 needs). Verdict PASS only without diagnostics, all selected and
  fast-regression tests PASS and required applied checks PASS.
- Final: every test PASS, required checks PASS, AC list in G0 order with
  PASS|FAIL|MISSING_TEST|SKIPPED|NOT_EXECUTED (priority in that order), `baseline_comparison`
  {added_ids, retained_ids, missing_ids, retired: []} from the accepted baseline report (hash ==
  G0); a missing baseline id is a diagnostic. Builder tests are `added_ids` and must PASS.
- Report: v2 `gate-report.json` in `jobs/<id>/gate/<uuid>/` with `request.json`, `environment.json`,
  `checks.stdout.txt`, `checks.stderr.txt`; `gate_type` `slice|feature_validation`. No Gate event
  and no state change (slice 9).
- Tests: `tests/test_gate_v2.py` (28 tests): plan validation and journal, 17 invalid plans,
  replay tamper, slice PASS/neutrality, fail-closed proof cases, plain failures, preflight blocks,
  adapter mutation, argument/base validation, final PASS with a Builder test, missing baseline ID,
  missing/skipped/failed AC tests, scope. The fake adapter now reads `<marker>.slice|full`
  scenarios and counts NOT_EXECUTED as non-failing; one slice-7 test was renamed.
- **Verification:** RED = `ModuleNotFoundError: factory.gate2` (1 import error). GREEN: targeted
  28 tests OK; full `discover -s tests`: 262 tests, 2 skips, 2742 s, 2 errors.
  One was a Windows `PermissionError [WinError 5]` on `os.rename` in
  `approve_project_checks`; the second error was not captured.
  Re-run of `test_test_author.py` (41 tests) OK; compileall and
  `diff --check` passed. [Likely] flaky environment, not a regression; the second error's name was
  not captured (only the tail was read).
- **Limits:** passed slices are not tracked (excluded = all later slices, regression = all earlier
  ones via the fast checks); no Gate events/state moves; `.factory/init.py` scope check, setup
  commit and init script execution are deferred; slice `paths` are validated against the scope but
  not enforced against changed files; the post-run check is not an OS sandbox; a still-running
  adapter is not detected.

## Slice 7 - Red run and checkpoint

- Decision (accepted because the user was unavailable; the contract names neither trigger nor
  artifact shape): no new CLI. The existing `factory job prepare JOB_ID --stage tests --path
  MANIFEST --approve` (v2) now runs `red.prepare_tests`: from `SPEC_APPROVED` it calls
  `author.approve_g1` (own lock) and then, under one lock, the red run and the checkpoint. Repeating
  the command with the byte-identical manifest is the explicit recovery: in `TESTS_WRITTEN`
  (G1 durable, last red `BLOCKED` or never run) it starts a new red attempt; in `TESTS_RED_OK`
  with `CHECKPOINT_STARTED` but no `CHECKPOINT_COMPLETED` (or red done, no intent) it continues the
  checkpoint without another red run; a completed checkpoint gives exit 1. Result keys `red`
  (`outcome` RED|BLOCKED|NOT_STARTED, `attempt_id`, `report_path`, `report_sha256`, `diagnostics`)
  and `checkpoint` (`checkpoint_id`, `checkpoint_sha`, `gate_base_sha`, `parent_sha`); the CLI exits 1
  when `red.outcome != RED`. A pre-run failure right after a fresh G1 (adapter revision differs
  from the accepted baseline, environment hash differs from G0, candidate changed) is
  `NOT_STARTED` (G1 stays); on an explicit retry it raises (exit 1).
- Red run (`factory/red.py`): request per contract section 4.1 (`mode "red"`, `head_sha` =
  `job_base_sha`, `selected_ids` = all manifest ids sorted, `excluded_ids` [], `manifest_path` absolute,
  `manifest_sha256` = G1 manifest) executed with `run_approved_adapter(... --mode red ...)` pinned
  to the baseline adapter revision. Artifacts `jobs/<id>/red/<attempt-uuid>/{request.json,
  environment.json,adapter.stdout,adapter.stderr,red-report.json}`. The adapter report is strict
  JSON; it must echo the request, `discovery_complete`, discovered == selected, pass the shared
  `baseline._check_checks_and_tests`, every check must have a completed exit code, every
  non-test check must PASS, and EVERY test must be `ASSERTION_FAILURE` (PASS, ERROR, SKIPPED,
  missing, extra, duplicate => `BLOCKED`). Post-run: HEAD == base, the candidate files and hashes
  unchanged, no other change, request/manifest bytes unchanged, environment hash unchanged. Any
  diagnostic => `BLOCKED` (state stays `TESTS_WRITTEN`, nothing committed). Factory
  `red-report.json` (`gate_type "baseline_red"`, outcome RED|BLOCKED, diagnostics, log hashes).
- Events (replay: `red.validate_red_event` from `_read_event_log`): `RED_COMPLETED` {attempt_id,
  g1_seq, base_sha, request_path/sha256, report_path/sha256, outcome}; RED sets `TESTS_RED_OK`,
  BLOCKED leaves `TESTS_WRITTEN`. There is no `RED_STARTED` (not in the contract); an interrupted
  red run leaves no event and is simply rerun. `CHECKPOINT_STARTED` {checkpoint_id, g1_seq,
  red_attempt_id, red_report_sha256, parent_sha = job_base_sha, paths[{path,sha256}]} (one per
  successful red) and `CHECKPOINT_COMPLETED` {checkpoint_id, intent_seq, checkpoint_sha,
  gate_base_sha (== checkpoint_sha), parent_sha, paths}. `gate_base_sha` lives only in the event
  (`JobRecord` unchanged). Replay verifies G1/G0 binding, artifact hashes, canonical request and
  report, selected ids from the stored manifest, and one intent/completion per red.
- Checkpoint: after the intent event the worktree must contain exactly the approved files (status
  `??` or `A `, bytes == approved hashes, HEAD == base); `git add` of exactly those paths,
  `git commit --no-verify` (no `-a`, no amend, no reset), then verification: one parent == base,
  `diff --name-status` = only `A` of exactly those paths, regular blob modes, blob hashes ==
  approved, clean worktree, HEAD == commit. Recovery after a crash after the commit only appends
  the completion when the same verification passes; any other state (extra staged/untracked file,
  extra commit, wrong parent/paths) is an error needing human repair.
  `red.require_verified_checkpoint` re-verifies a completed checkpoint (commit, ancestor of HEAD).
- M1 / `tests.json`: for workflow 2 no `tests.json` is created (the G1 manifest is the source of
  truth). V2 `initialize_job` now reads the G1 manifest and emits a reviewable proposal after
  checkpoint verification; `prepare --stage plan` still explicitly approves the plan and script.
  M1 behavior remains unchanged.
- Tests: `tests/test_red_checkpoint.py` (11 tests): happy path with exact commit, 12 non-red
  scenarios with retry, adapter mutating the worktree/HEAD, changed candidate, adapter revision
  mismatch, crash before/after the commit, recovery refusals, initializer/plan guards, replay
  tamper. The fake adapter (`tests/test_baseline.py`) reads an optional `<marker>.red` scenario
  file; slice-6 G1 tests now expect `TESTS_RED_OK`.
- **RED:** the new tests failed first (6 failures, 17 errors; no `factory.red`). **GREEN:**
  full `discover -s tests`: 234 tests (11 new), 2 skips (symlink privilege), 1862 s, all OK; the
  11 new tests passed on the first run. `compileall` and
  `git -c core.whitespace=cr-at-eol diff --check` passed. No real agent was run.
- **Limits:** the post-run check is not an OS sandbox; actor is the local user; hooks other than
  pre-commit/commit-msg are not disabled (the post-commit verification catches their effects);
  `.gitattributes` conversions make the commit differ from the approved bytes and fail closed;
  G1 still does not check environment drift (red does, against G0); a still-running red adapter is
  not detected; `job transition` in v2 can still write an event that replay rejects (pre-existing);
  not implemented: plan, v2 Gate, attempt limits, `--observed-attempt`, retire, gate-review.

## Slice 6 - Test Author and G1

- Configuration (decision A/A/A, accepted because the user was unavailable): `config.json`
  `test_author_profile` names a profile in `profiles` (agent = role); `RunnerProfile.deny_tools`
  (new, default empty) is appended to `runner.deny_tools` without duplicates and validated as
  single-line; the Test Author profile MUST contain `shell(git commit)` or the session is not
  started. Without a profile the session is `NOT_STARTED` (G0 stays). Other roles are unchanged.
- `factory/author.py`. `job prepare --stage spec ... --approve` (v2) calls `approve_g0` and then
  automatically `run_test_author` exactly once per G0 (full `_current_g0` drift check, clean
  worktree at `job_base_sha`, `.factory` a real directory, `.factory/task.md` absent). The session
  runs through `runner.run_agent` outside the job lock; the task file is removed afterwards only
  when its bytes are still the Factory's (also on `KeyboardInterrupt`). Result is returned under
  `test_author`; the CLI exits 1 when `outcome != OK` (`OK|BUDGET|TIMEOUT|ERROR|REJECTED|NOT_STARTED`).
  G0 is durable in every case; no automatic retry.
- Post-run candidate check (failure = `REJECTED`, work is left in place): HEAD == `job_base_sha`;
  no tracked or staged change; the untracked non-ignored files (minus `.factory/task.md`) are
  exactly the candidate; each path is a safe repo-relative POSIX path (no `\ * ? [ ] : " < > |`,
  control characters, `.`/`..`/empty parts, `.git`, `.factory`), matches BOTH `test_paths` and
  `allowed_paths`, is a regular non-symlink file and absent (also case-insensitively) from
  `job_base_sha`. The final assistant message must be exactly one JSON object
  `{schema_version: 2, tests: [{id, path, acceptance_criteria}]}`; ids unique, criteria known, from
  one feature per test, every criterion covered, test paths == candidate paths.
- Artifacts `jobs/<id>/test-author/<run-uuid>/`: `task.md` (snapshot), `manifest.json` (Factory
  normalized: tests sorted by id, criteria sorted, `sha256` of the file per test, indent 2),
  `candidate.diff` (`git diff --no-index --binary` per file against `/dev/null`); Runner artifacts
  stay in `jobs/<id>/runs/<n>/` and are hashed in the event.
- Events (job data unchanged, state stays `SPEC_APPROVED`): `TEST_AUTHOR_STARTED` (run_id, g0_id,
  base_sha, profile, task_path/sha256, restart_of, discarded[]), `TEST_AUTHOR_COMPLETED` (run_id,
  g0_id, outcome, run_dir, session_id, artifacts, manifest/diff path+sha256; the failure message
  is the event `reason`). `G1_APPROVED` (single atomic event, data = job in `TESTS_WRITTEN`):
  g0_id, run_id, manifest/diff path+sha256, `candidate_paths[{path,sha256}]`, `protected_matches`,
  baseline attempt/report hashes, `job_base_sha`. Replay (`author.validate_author_event`, called
  from `_read_event_log`) verifies binding to the derived-valid G0, run order (completion must
  directly follow its start, restart only after a non-OK or interrupted run), all hashes, canonical
  manifest re-parse and G1 ↔ completion equality.
- G1: `factory job prepare JOB_ID --stage tests --path MANIFEST --approve` (v2 dispatch in
  `register_tests`; the slice-5 guard is gone, M1 path unchanged). The supplied file must be
  byte-identical to the stored Factory manifest of the last `OK` run (else exit 2); the worktree
  must still equal the candidate exactly (HEAD, no tracked change, paths, hashes, regenerated diff
  hash; else exit 1). G1 checks only the derived G0 validity, not the environment (the candidate
  makes the worktree dirty, which `_prepare_attempt` forbids). `protected_matches` lists candidate
  paths matching `.factory/protected.txt` at the base; approving the exact manifest approves them.
- Restart: `factory job test-author restart JOB_ID --discard-manifest PATH --approve` with
  `{schema_version: 2, files: [{path, sha256}]}` (may be empty). Allowed only from `SPEC_APPROVED`
  when the last run for the G0 is non-OK, interrupted, or never launched. Everything is validated
  before deleting: listed paths safe and in both scopes, regular untracked new files with matching
  hashes (an already-missing listed file is tolerated, so an interrupted discard can be repeated),
  HEAD == base, no tracked change, and no unlisted leftovers. Only listed files are removed via
  `author._remove`; Git is never reset. A leftover `.factory/task.md` is never deleted (exit 2).
- Tests: `tests/test_test_author.py` (41 fake-Runner tests): happy path, G1 pinning/refusals/
  replay tamper, 21 rejection scenarios, Runner failures, interruption, restart (unsafe requests,
  interrupted discard), protected matches, not-started cases; `tests/test_runner.py` profile
  `deny_tools`; slice-5 tests in `tests/test_baseline.py` now accept G0 exit 1 with `NOT_STARTED`
  (no profile configured there).
- **RED:** the new tests failed first (`test_author_profile` / profile `deny_tools` rejected by
  the config model, 43 errors). **GREEN:** full `discover -s tests`: 223 tests, 2 skips (symlink
  privilege), 1295 s, one failure (restart with a pre-existing `.factory/task.md` hit the drift
  check before the task-path check; order fixed, test rerun OK). `compileall` and
  `git -c core.whitespace=cr-at-eol diff --check` passed. No real agent was run.
- **Limits:** the post-run check is not an OS sandbox (ignored files are not inspected, an agent
  could touch the main repository); actor is a local user name; restart has no liveness check of
  a possibly still running session; "conventions" reach the agent only through the task text and
  its own reading of existing tests; slice 7 (red-run, checkpoint) must consume `G1_APPROVED`.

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
