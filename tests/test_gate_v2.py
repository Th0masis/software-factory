import copy
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:
    import test_baseline as baseline_tests
    import test_red_checkpoint as red_tests
    import test_test_author as author_tests
except ImportError:
    from tests import test_baseline as baseline_tests
    from tests import test_red_checkpoint as red_tests
    from tests import test_test_author as author_tests

from factory.adapter import AdapterConfig
from factory.cli import main as cli_main
from factory.gate2 import _slice_proof

SAVE = "tests/test_profile.py::test_save"
REJECT = "tests/test_profile.py::test_reject"
DELETE = "tests/test_delete.py::test_delete"
OLD = "tests/test_a.py::test_one"
BUILDER = "tests/test_builder.py::test_extra"

PLAN = {
    "schema_version": 2,
    "features": [
        {
            "id": "feature-1",
            "title": "Profile",
            "acceptance_criteria": ["AC-001", "AC-002"],
            "slices": [
                {
                    "id": "s1",
                    "goal": "save",
                    "paths": ["src/profile.py"],
                    "acceptance_criteria": ["AC-001"],
                    "test_ids": [SAVE],
                },
                {
                    "id": "s2",
                    "goal": "reject",
                    "paths": ["src/validate.py"],
                    "acceptance_criteria": ["AC-002"],
                    "test_ids": [REJECT],
                },
            ],
        },
        {
            "id": "feature.2",
            "title": "Delete",
            "acceptance_criteria": ["AC-003"],
            "slices": [
                {
                    "id": "s3",
                    "goal": "delete",
                    "paths": ["src/delete.py"],
                    "acceptance_criteria": ["AC-003"],
                    "test_ids": [DELETE],
                }
            ],
        },
    ],
}


def _plan(edit=None):
    plan = copy.deepcopy(PLAN)
    if edit is not None:
        edit(plan)
    return plan


def _results(*pairs):
    return [[test_id, outcome, "evidence" if outcome in {"ERROR", "ASSERTION_FAILURE"} else None]
            for test_id, outcome in pairs]


class GateV2Tests(red_tests.RedCheckpointTests):
    def _approve_plan(self, plan=None, script="pass\n", approve=True, with_script=True):
        plan_path = self._write("plan.json", json.dumps(PLAN if plan is None else plan))
        script_path = self._write("init.py", script)
        extra = (["--init-script", str(script_path)] if with_script else []) + (
            ["--approve"] if approve else []
        )
        result = self._cli(
            "job", "prepare", self.job_id, "--stage", "plan", "--path", str(plan_path), *extra
        )
        if approve and result.returncode == 0:
            self.checkpoint = self._head()
        return result

    def _ready(self):
        self._g0_with_author()
        self.assertEqual(self._g1().returncode, 0)
        self.checkpoint = self._head()
        self.marker.unlink(missing_ok=True)

    def _planned(self):
        self._ready()
        result = self._approve_plan()
        self.assertEqual(result.returncode, 0, result.stderr)

    def _scenario(self, mode, *pairs, **extra):
        path = self.marker.with_name(self.marker.name + "." + mode)
        path.write_text(json.dumps({"tests": _results(*pairs), **extra}), encoding="utf-8")
        self.marker.unlink(missing_ok=True)

    def _slice_run(self, slice_id="s2", pairs=None, base=None, **extra):
        pairs = pairs or {
            "s1": [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "NOT_EXECUTED"), (DELETE, "NOT_EXECUTED")],
            "s2": [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "NOT_EXECUTED")],
        }[slice_id]
        self._scenario("slice", *pairs, **extra)
        return self._gate("fast", base or self.checkpoint, slice_id)

    def _full_run(self, pairs=None, base=None, **extra):
        pairs = pairs if pairs is not None else [
            (OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "PASS"), (BUILDER, "PASS"),
        ]
        self._scenario("full", *pairs, **extra)
        return self._gate("full", base or self.checkpoint)

    def _gate(self, mode, base, slice_id=None):
        extra = ["--slice", slice_id] if slice_id else []
        return self._cli("job", "gate", self.job_id, "--base", base, "--mode", mode, *extra)

    def _report(self, result):
        return json.loads(result.stdout)["report"]

    def _commit(self, name, content="value\n"):
        target = self.worktree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        self._git(self.worktree, "add", "--", name)
        self._git(self.worktree, "commit", "--quiet", "-m", f"builder {name}")
        return self._head()

    def _assert_refused(self, result, code):
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def _assert_fail(self, result, fragment=None):
        self.assertEqual(result.returncode, 1, result.stderr)
        report = self._report(result)
        self.assertEqual(report["verdict"], "FAIL")
        if fragment is not None:
            self.assertTrue(
                any(fragment in item for item in report["diagnostics"]), report["diagnostics"]
            )
        return report

    def _invoke_cli(self, args, runner):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("factory.cli.Path.cwd", return_value=self.factory_root):
            with patch("factory.runner.run_agent", side_effect=runner):
                with redirect_stdout(stdout), redirect_stderr(stderr):
                    code = cli_main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_v2_initializer_produces_a_reviewable_plan_candidate(self):
        self._g0_with_author()
        self.assertEqual(self._g1().returncode, 0)
        self.agent_impl = lambda _cwd: self._result(
            text=json.dumps({"plan": PLAN, "init_script": "pass\n"})
        )

        initialized = self._cli(
            "job", "initialize", self.job_id, "--profile", "test-author"
        )

        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        event = self._events()[-1]
        self.assertEqual(event["type"], "INITIALIZER_RUN_COMPLETED")
        self.assertIn("schema_version 2", self.calls[-1]["task"].decode())
        approved = self._cli(
            "job",
            "prepare",
            self.job_id,
            "--stage",
            "plan",
            "--path",
            str(self.job_dir / event["plan_path"]),
            "--init-script",
            str(self.job_dir / event["init_script_path"]),
            "--approve",
        )
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(self._state(), "BUILDING")

    def test_v2_run_builds_slices_records_gates_and_finishes_review(self):
        self._planned()
        call_count = 0
        slice_pairs = {
            "s1": [(OLD, "PASS", None), (SAVE, "PASS", None), (REJECT, "NOT_EXECUTED", None), (DELETE, "NOT_EXECUTED", None)],
            "s2": [(OLD, "PASS", None), (SAVE, "PASS", None), (REJECT, "PASS", None), (DELETE, "NOT_EXECUTED", None)],
            "s3": [(OLD, "PASS", None), (SAVE, "PASS", None), (REJECT, "PASS", None), (DELETE, "PASS", None)],
        }

        def fake_builder(_role, _profile, task_file, worktree, _session_name):
            nonlocal call_count
            call_count += 1
            task = Path(task_file).read_text(encoding="utf-8")
            slice_id = next(item for item in ("s1", "s2", "s3") if f"Slice: {item}\n" in task)
            item = next(
                item for feature in PLAN["features"] for item in feature["slices"]
                if item["id"] == slice_id
            )
            target = worktree / item["paths"][0]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"implemented = {call_count}\n", encoding="utf-8")
            self._git(worktree, "add", "--", item["paths"][0])
            self._git(worktree, "commit", "--quiet", "-m", f"builder {slice_id}")
            self.marker.with_name(self.marker.name + ".slice").write_text(
                json.dumps({"tests": slice_pairs[slice_id]}), encoding="utf-8"
            )
            if slice_id == "s3":
                self.marker.with_name(self.marker.name + ".full").write_text(
                    json.dumps(
                        {
                            "tests": [
                                (OLD, "PASS", None),
                                (SAVE, "PASS", None),
                                (REJECT, "PASS", None),
                                (DELETE, "PASS", None),
                            ]
                        }
                    ),
                    encoding="utf-8",
                )
            return self._result(text=f"Completed {slice_id}")

        code, stdout, stderr = self._invoke_cli(
            ["job", "run", self.job_id, "--profile", "test-author"], fake_builder
        )

        self.assertEqual(code, 0, stderr + stdout)
        self.assertEqual(call_count, 3)
        self.assertEqual(json.loads(stdout)["job"]["state"], "REVIEW")
        self.assertEqual(
            [event["type"] for event in self._events()].count("BUILDER_ATTEMPT_STARTED"),
            3,
        )
        self.assertEqual(
            [event["type"] for event in self._events()].count("SLICE_GATE_RECORDED"),
            3,
        )
        self.assertEqual(
            [event["type"] for event in self._events()].count("FINAL_GATE_RECORDED"),
            1,
        )
        self.assertTrue(all(item["passes"] for item in json.loads(
            (self.job_dir / "features.json").read_text(encoding="utf-8")
        )["features"][0]["slices"]))
        self.assertEqual(self._status(), "")
        self.assertTrue((self.worktree / ".factory" / "init.py").is_file())
        self.assertFalse((self.worktree / ".factory" / "task.md").exists())

    def test_exhausted_v2_gate_batch_returns_three_before_starting_builder(self):
        self._planned()
        self._commit("src/profile.py")
        self._scenario(
            "slice",
            (OLD, "PASS"),
            (SAVE, "ASSERTION_FAILURE"),
            (REJECT, "NOT_EXECUTED"),
            (DELETE, "NOT_EXECUTED"),
        )
        from factory.gate2 import evaluate_gate_v2

        for _ in range(3):
            result = evaluate_gate_v2(
                self.factory_root,
                self.job_id,
                self.checkpoint,
                "fast",
                "s1",
                record=True,
            )
            self.assertEqual(result.verdict, "FAIL")
        starts_before = self._count("GATE_ATTEMPT_STARTED")

        def runner_must_not_start(*_args):
            raise AssertionError("exhausted Gate batch must block the Builder")

        code, _stdout, stderr = self._invoke_cli(
            ["job", "run", self.job_id, "--profile", "test-author"],
            runner_must_not_start,
        )

        self.assertEqual(code, 3, stderr)
        self.assertEqual(self._count("GATE_ATTEMPT_STARTED"), starts_before)
        self.assertNotIn("BUILDER_ATTEMPT_STARTED", self._types())

    # Plan approval

    def test_v2_plan_is_validated_and_journaled_and_enters_building(self):
        self._ready()
        before = len(self._events())

        result = self._approve_plan()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._types()[before:], ["PLAN_APPROVAL_STARTED", "PLAN_APPROVED"]
        )
        event = self._events()[-1]
        checkpoint = [e for e in self._events() if e["type"] == "CHECKPOINT_COMPLETED"][-1]
        g0 = [e for e in self._events() if e["type"] == "G0_APPROVED"][-1]
        g1 = [e for e in self._events() if e["type"] == "G1_APPROVED"][-1]
        self.assertEqual(self._state(), "BUILDING")
        self.assertEqual(event["checkpoint_id"], checkpoint["checkpoint_id"])
        self.assertEqual(event["spec_sha256"], g0["spec_sha256"])
        self.assertEqual(event["scope_sha256"], g0["scope_sha256"])
        self.assertEqual(event["tests_sha256"], g1["manifest_sha256"])
        import hashlib

        stored = (self.job_dir / event["plan_path"]).read_bytes()
        self.assertEqual(hashlib.sha256(stored).hexdigest(), event["plan_sha256"])
        self.assertEqual(json.loads(stored), PLAN)
        self.assertEqual(
            hashlib.sha256((self.job_dir / event["init_script_path"]).read_bytes()).hexdigest(),
            event["init_script_sha256"],
        )
        self.assertEqual(self._head(), self.checkpoint)
        self.assertTrue((self.worktree / ".factory" / "init.py").is_file())
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

    def test_interrupted_plan_setup_commit_is_recovered_without_a_second_commit(self):
        self._ready()
        from factory import gate2

        append = gate2._append_event

        def interrupt_after_setup(job_dir, current, job, kind, reason, details):
            if kind == "PLAN_APPROVED":
                raise KeyboardInterrupt
            return append(job_dir, current, job, kind, reason, details)

        with patch("factory.gate2._append_event", side_effect=interrupt_after_setup):
            with self.assertRaises(KeyboardInterrupt):
                self._approve_plan()

        self.assertEqual(self._types()[-1], "PLAN_APPROVAL_STARTED")
        setup_commit = self._head()
        self.assertNotEqual(setup_commit, self.checkpoint)
        self.assertEqual(
            self._git(
                self.worktree,
                "rev-list",
                "--count",
                f"{self.checkpoint}..{setup_commit}",
            ).strip(),
            "1",
        )

        recovered = self._approve_plan()

        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        event = self._events()[-1]
        self.assertEqual(event["setup_commit"], setup_commit)
        self.assertEqual(self._head(), setup_commit)
        self.assertEqual(self._count("PLAN_APPROVAL_STARTED"), 1)

    def test_v2_plan_needs_approval_script_checkpoint_and_is_approved_once(self):
        self._crash_before_commit()
        self.assertNotEqual(self._approve_plan().returncode, 0)
        self.assertEqual(self._g1().returncode, 0)
        self._assert_refused(self._approve_plan(approve=False), 2)
        self._assert_refused(self._approve_plan(with_script=False), 2)
        self._assert_refused(self._approve_plan(script="def broken(:\n"), 2)
        self.assertNotIn("PLAN_APPROVED", self._types())
        self.assertEqual(self._approve_plan().returncode, 0)
        self._assert_refused(self._approve_plan(), 2)
        self.assertEqual(self._count("PLAN_APPROVED"), 1)

    def test_v2_plan_rejects_unsafe_unmapped_or_cross_feature_mappings(self):
        def slice_of(plan, slice_id):
            return next(
                item for feature in plan["features"] for item in feature["slices"]
                if item["id"] == slice_id
            )

        def feature_of(plan, feature_id):
            return next(item for item in plan["features"] if item["id"] == feature_id)

        edits = {
            "unknown test": lambda p: slice_of(p, "s1")["test_ids"].append("tests/x.py::unknown"),
            "test in two slices": lambda p: slice_of(p, "s2")["test_ids"].append(SAVE),
            "test in a slice of another feature": lambda p: (
                slice_of(p, "s3")["test_ids"].append(SAVE),
                slice_of(p, "s1")["test_ids"].clear(),
                slice_of(p, "s1")["test_ids"].append(REJECT),
                slice_of(p, "s2")["test_ids"].clear(),
                slice_of(p, "s2")["test_ids"].append(DELETE),
                slice_of(p, "s3")["test_ids"].remove(DELETE),
            ),
            "unmapped test": lambda p: slice_of(p, "s3")["test_ids"].remove(DELETE) or slice_of(
                p, "s3"
            )["test_ids"].append(SAVE),
            "test AC not in its slice": lambda p: slice_of(p, "s1")["acceptance_criteria"].__setitem__(
                0, "AC-002"
            ),
            "AC of another feature in a slice": lambda p: slice_of(p, "s1")[
                "acceptance_criteria"
            ].append("AC-003"),
            "AC not referenced by any slice": lambda p: feature_of(p, "feature-1")[
                "slices"
            ].pop(),
            "unknown AC": lambda p: feature_of(p, "feature-1")["acceptance_criteria"].append("AC-099"),
            "missing feature": lambda p: p["features"].pop(),
            "unknown feature": lambda p: feature_of(p, "feature.2").__setitem__("id", "feature-9"),
            "path outside scope": lambda p: slice_of(p, "s1")["paths"].__setitem__(0, "docs/a.md"),
            "glob path": lambda p: slice_of(p, "s1")["paths"].__setitem__(0, "src/*.py"),
            "parent path": lambda p: slice_of(p, "s1")["paths"].__setitem__(0, "src/../x.py"),
            "duplicate slice id": lambda p: slice_of(p, "s2").__setitem__("id", "s1"),
            "empty slice tests": lambda p: slice_of(p, "s3")["test_ids"].clear(),
            "extra field": lambda p: p.__setitem__("extra", 1),
            "wrong schema": lambda p: p.__setitem__("schema_version", 1),
        }
        self._ready()
        for name, edit in edits.items():
            with self.subTest(name):
                result = self._approve_plan(_plan(edit))
                self._assert_refused(result, 2)
                self.assertNotIn("PLAN_APPROVED", self._types())
        self.assertFalse((self.job_dir / "plan").exists())

    def test_replay_rejects_altered_plan_evidence(self):
        self._planned()
        event = self._events()[-1]
        stored = self.job_dir / event["plan_path"]
        original = stored.read_bytes()
        stored.write_bytes(original + b" ")
        self.assertNotEqual(self._cli("job", "status", self.job_id).returncode, 0)
        stored.write_bytes(original)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

        def tamper(events):
            events[-1]["plan_sha256"] = "0" * 64

        self._rewrite_events(tamper)
        self.assertNotEqual(self._cli("job", "status", self.job_id).returncode, 0)

    # Slice Gate

    def test_slice_gate_runs_selected_tests_without_pending_ones_and_stays_neutral(self):
        self._planned()
        events = self._events()
        state = self._cli("job", "status", self.job_id).stdout

        result = self._slice_run("s2")

        self.assertEqual(result.returncode, 0, result.stderr)
        report = self._report(result)
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(
            (report["gate_type"], report["feature_ids"], report["slice_id"]),
            ("slice", ["feature-1"], "s2"),
        )
        g0 = [e for e in self._events() if e["type"] == "G0_APPROVED"][-1]
        g1 = [e for e in self._events() if e["type"] == "G1_APPROVED"][-1]
        plan_event = self._events()[-1]
        self.assertEqual(
            (
                report["candidate_sha"],
                report["job_base_sha"],
                report["gate_base_sha"],
                report["comparison_base_sha"],
                report["head_sha"],
            ),
            (None, self.branch_sha, self.checkpoint, self.checkpoint, self.checkpoint),
        )
        self.assertEqual(report["inputs"]["spec_sha256"], g0["spec_sha256"])
        self.assertEqual(report["inputs"]["tests_sha256"], g1["manifest_sha256"])
        self.assertEqual(report["inputs"]["slice_plan_sha256"], plan_event["plan_sha256"])
        self.assertEqual(report["inputs"]["scope_sha256"], g0["scope_sha256"])
        self.assertEqual((report["acceptance_criteria"], report["baseline_comparison"]), ([], None))
        self.assertEqual(report["exceptions"], [])
        self.assertEqual(report["scope"], {"changed_paths": [], "violations": []})
        self.assertEqual({t["id"]: t["outcome"] for t in report["tests"]}[DELETE], "NOT_EXECUTED")

        attempt = self.job_dir / "gate" / report["attempt_id"]
        request = json.loads((attempt / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (request["mode"], request["head_sha"], request["selected_ids"], request["excluded_ids"]),
            ("slice", self.checkpoint, [REJECT], [DELETE]),
        )
        self.assertEqual(request["manifest_sha256"], g1["manifest_sha256"])
        self.assertEqual(request["request_sha256"], report["inputs"]["request_sha256"])
        self.assertEqual(json.loads(self.marker.read_text(encoding="utf-8"))[:2], ["--mode", "slice"])
        self.assertTrue((attempt / "environment.json").is_file())
        self.assertEqual(self._events(), events)
        self.assertEqual(self._cli("job", "status", self.job_id).stdout, state)

        first = self._slice_run("s1")
        self.assertEqual(first.returncode, 0, first.stderr)
        request = json.loads(
            (self.job_dir / "gate" / self._report(first)["attempt_id"] / "request.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual((request["selected_ids"], request["excluded_ids"]), ([SAVE], [DELETE, REJECT]))

    def test_slice_gate_fails_closed_without_proof_of_the_selection(self):
        self._planned()
        cases = {
            "selected test missing": (
                [(OLD, "PASS"), (SAVE, "PASS"), (DELETE, "NOT_EXECUTED")],
                "selected test " + REJECT,
            ),
            "selected test not executed": (
                [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "NOT_EXECUTED"), (DELETE, "NOT_EXECUTED")],
                "selected test " + REJECT,
            ),
            "pending test executed": (
                [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "PASS")],
                "excluded test " + DELETE,
            ),
            "pending test failed": (
                [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "ASSERTION_FAILURE")],
                "excluded test " + DELETE,
            ),
            "regression not executed": (
                [(OLD, "NOT_EXECUTED"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "NOT_EXECUTED")],
                "regression",
            ),
        }
        for name, (pairs, fragment) in cases.items():
            with self.subTest(name):
                self._assert_fail(self._slice_run("s2", pairs), fragment)

        with self.subTest("echoed selection changed"):
            self._assert_fail(self._slice_run("s2", report={"excluded_ids": []}), "selection")
        with self.subTest("incomplete discovery"):
            self._assert_fail(self._slice_run("s2", report={"discovery_complete": False}), "discovery")
        with self.subTest("missing check"):
            self.marker.unlink(missing_ok=True)
            self._assert_fail(
                self._slice_run(
                    "s2",
                    report={"checks": [{"id": "build", "kind": "build", "status": "PASS", "exit_code": 0}]},
                ),
                "each configured check",
            )
        self.assertEqual(self._count("PLAN_APPROVED"), 1)

    def test_slice_gate_reports_failing_tests_and_builds_as_plain_fail(self):
        self._planned()
        cases = {
            "selected assertion": ([(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "ASSERTION_FAILURE"),
                                    (DELETE, "NOT_EXECUTED")], {}),
            "regression error": ([(OLD, "ERROR"), (SAVE, "PASS"), (REJECT, "PASS"),
                                  (DELETE, "NOT_EXECUTED")], {}),
            "build": ([(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "NOT_EXECUTED")],
                      {"build": "FAIL"}),
        }
        for name, (pairs, extra) in cases.items():
            with self.subTest(name):
                report = self._assert_fail(self._slice_run("s2", pairs, **extra))
                self.assertEqual(report["diagnostics"], [])

    def test_slice_gate_blocks_scope_protected_dirty_and_changed_tests_before_running(self):
        self._planned()
        self._commit("src/validate.py")
        head = self._head()
        self.assertEqual(self._slice_run("s2", base=self.checkpoint).returncode, 0)

        self._commit("docs/other.md")
        self.marker.unlink(missing_ok=True)
        report = self._assert_fail(self._slice_run("s2", base=self.checkpoint), "scope")
        self.assertEqual(report["scope"]["violations"], ["docs/other.md"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(report["checks"], [])

        self._git(self.worktree, "reset", "--quiet", "--hard", head)
        (self.worktree / "src" / "dirty.py").write_text("x\n", encoding="utf-8")
        self.marker.unlink(missing_ok=True)
        self._assert_fail(self._slice_run("s2", base=self.checkpoint), "clean")
        self.assertFalse(self.marker.exists())
        (self.worktree / "src" / "dirty.py").unlink()

        self._commit(".factory/checks.py")
        self._assert_fail(self._slice_run("s2", base=self.checkpoint), "protected")

    def test_slice_gate_blocks_an_approved_test_changed_by_the_builder(self):
        self._planned()
        self._commit("tests/test_delete.py", "def test_delete():\n    assert True\n")
        report = self._assert_fail(self._slice_run("s2", base=self.checkpoint))
        self.assertTrue(any("test_delete.py" in item for item in report["diagnostics"]))
        self.assertFalse(self.marker.exists())

    def test_slice_gate_detects_an_adapter_that_changes_the_worktree_or_head(self):
        self._planned()
        self._assert_fail(self._slice_run("s2", write="README.md"), "changed")
        self._git(self.worktree, "checkout", "--quiet", "--", "README.md")
        self._assert_fail(self._slice_run("s2", commit=True), "HEAD changed")

    def test_gate_arguments_and_base_are_validated(self):
        self._planned()
        self._assert_refused(self._gate("fast", self.checkpoint), 2)
        self._assert_refused(self._gate("full", self.checkpoint, "s1"), 2)
        self._assert_refused(self._gate("fast", self.checkpoint, "nope"), 2)
        self._assert_refused(self._gate("fast", self.branch_sha, "s1"), 2)
        self._assert_refused(self._gate("fast", "abc123", "s1"), 2)
        self._assert_refused(self._gate("full", self.branch_sha), 2)
        head = self._commit("src/profile.py")
        self._assert_refused(self._gate("full", head), 2)
        self.assertFalse(self.marker.exists())

    def test_gate_needs_a_verified_checkpoint_and_an_approved_plan(self):
        self._ready()
        result = self._gate("fast", self.checkpoint, "s1")
        self._assert_refused(result, 1)
        self.assertIn("plan", result.stderr)
        self.assertFalse(self.marker.exists())

    # Final Gate

    def test_final_gate_evaluates_every_feature_ac_and_the_baseline_inventory(self):
        self._planned()
        self._commit("tests/test_builder.py", "def test_extra():\n    pass\n")
        self._commit("src/profile.py")

        result = self._full_run()

        self.assertEqual(result.returncode, 0, result.stderr)
        report = self._report(result)
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["diagnostics"], [])
        self.assertEqual(
            (report["gate_type"], report["feature_ids"], report["slice_id"]),
            ("feature_validation", ["feature-1", "feature.2"], None),
        )
        self.assertEqual(
            (report["comparison_base_sha"], report["gate_base_sha"], report["head_sha"]),
            (self.checkpoint, self.checkpoint, self._head()),
        )
        self.assertEqual(
            report["acceptance_criteria"],
            [
                {"feature_id": "feature-1", "id": "AC-001", "status": "PASS", "test_ids": [SAVE]},
                {"feature_id": "feature-1", "id": "AC-002", "status": "PASS", "test_ids": [REJECT]},
                {"feature_id": "feature.2", "id": "AC-003", "status": "PASS", "test_ids": [DELETE]},
            ],
        )
        self.assertEqual(
            report["baseline_comparison"],
            {
                "added_ids": sorted([SAVE, REJECT, DELETE, BUILDER]),
                "retained_ids": [OLD],
                "missing_ids": [],
                "retired": [],
            },
        )
        request = json.loads(
            (self.job_dir / "gate" / report["attempt_id"] / "request.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            (request["mode"], request["selected_ids"], request["excluded_ids"], request["manifest_path"]),
            ("full", [], [], None),
        )
        self.assertEqual(json.loads(self.marker.read_text(encoding="utf-8"))[:2], ["--mode", "full"])
        self.assertEqual(self._types()[-1], "PLAN_APPROVED")

    def test_final_gate_blocks_missing_baseline_tests_and_unproven_acs(self):
        self._planned()
        base = [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "PASS")]
        report = self._assert_fail(self._full_run(base[1:]), "baseline")
        self.assertEqual(report["baseline_comparison"]["missing_ids"], [OLD])

        cases = {
            "MISSING_TEST": ([item for item in base if item[0] != REJECT], "AC-002"),
            "SKIPPED": ([(OLD, "PASS"), (SAVE, "SKIPPED"), (REJECT, "PASS"), (DELETE, "PASS")], "AC-001"),
            "NOT_EXECUTED": (
                [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "NOT_EXECUTED")],
                "AC-003",
            ),
            "FAIL": (
                [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "ASSERTION_FAILURE"), (DELETE, "PASS")],
                "AC-002",
            ),
        }
        for status, (pairs, criterion) in cases.items():
            with self.subTest(status):
                report = self._assert_fail(self._full_run(pairs))
                found = {item["id"]: item["status"] for item in report["acceptance_criteria"]}
                self.assertEqual(found[criterion], status)
                self.assertEqual(
                    [key for key, value in found.items() if value != "PASS"], [criterion]
                )

    def test_final_gate_fails_for_a_failing_builder_test_build_or_wrong_evidence(self):
        self._planned()
        self._assert_fail(
            self._full_run(
                [(OLD, "PASS"), (SAVE, "PASS"), (REJECT, "PASS"), (DELETE, "PASS"),
                 (BUILDER, "ERROR")]
            )
        )
        self._assert_fail(self._full_run(build="FAIL"))
        self._assert_fail(self._full_run(report={"mode": "slice"}), "mode")
        self._assert_fail(self._full_run(report={"head_sha": "0" * 40}), "head_sha")
        self._assert_fail(self._full_run(exit_code=3), "exited")

    def test_final_gate_blocks_changes_outside_the_job_scope(self):
        self._planned()
        self._commit("docs/readme.md")
        self.marker.unlink(missing_ok=True)
        report = self._assert_fail(self._full_run(), "scope")
        self.assertEqual(report["scope"]["violations"], ["docs/readme.md"])
        self.assertFalse(self.marker.exists())


class SliceProofTests(unittest.TestCase):
    CONFIG = AdapterConfig.model_validate(
        {
            "checks": [
                {"id": "build", "kind": "build", "argv": ["x"], "required": True,
                 "timeout_seconds": 5, "completed_exit_codes": [0]},
                {"id": "fast", "kind": "test", "argv": ["x"], "required": True,
                 "timeout_seconds": 5, "completed_exit_codes": [0, 1]},
                {"id": "slow", "kind": "test", "argv": ["x"], "required": True,
                 "timeout_seconds": 5, "completed_exit_codes": [0, 1]},
            ],
            "test_discovery": {"mechanism": "fake"},
            "fast_regression_check_ids": ["fast"],
            "environment": {"interpreter": "python", "tools": [], "files": []},
        }
    )

    def _report(self, tests, statuses=None):
        statuses = {"build": "PASS", "fast": "PASS", "slow": "NOT_EXECUTED", **(statuses or {})}
        return {
            "checks": [
                {"id": key, "kind": kind, "status": statuses[key], "exit_code": 0}
                for key, kind in (("build", "build"), ("fast", "test"), ("slow", "test"))
            ],
            "tests": [
                {"id": test_id, "check_id": check, "outcome": outcome, "failure": None}
                for test_id, check, outcome in tests
            ],
        }

    def _proof(self, tests, statuses=None, selected=("a",), excluded=("p",)):
        request = {"selected_ids": list(selected), "excluded_ids": list(excluded)}
        return _slice_proof(self._report(tests, statuses), request, self.CONFIG)

    def test_only_selected_and_fast_regression_tests_may_execute(self):
        ok = [("a", "slow", "PASS"), ("r", "fast", "PASS"), ("p", "slow", "NOT_EXECUTED"),
              ("o", "slow", "NOT_EXECUTED")]
        self.assertEqual(self._proof(ok, {"slow": "PASS"}), [])
        extra = self._proof(
            [("a", "slow", "PASS"), ("r", "fast", "PASS"), ("p", "slow", "NOT_EXECUTED"),
             ("o", "slow", "PASS")],
            {"slow": "PASS"},
        )
        self.assertTrue(any("o" in item and "outside" in item for item in extra), extra)
        skipped = self._proof(
            [("a", "slow", "PASS"), ("r", "fast", "NOT_EXECUTED"), ("p", "slow", "NOT_EXECUTED")],
            {"slow": "PASS"},
        )
        self.assertTrue(any("regression" in item for item in skipped), skipped)
        unrun = self._proof([("a", "slow", "PASS"), ("p", "slow", "NOT_EXECUTED")], {"fast": "NOT_EXECUTED"})
        self.assertTrue(any("fast" in item for item in unrun), unrun)


if __name__ == "__main__":
    unittest.main()
