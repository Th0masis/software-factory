import importlib
import json
import subprocess
import unittest
from unittest.mock import patch

try:
    import test_baseline as baseline_tests
    import test_test_author as author_tests
except ImportError:
    from tests import test_baseline as baseline_tests
    from tests import test_test_author as author_tests

IDS = [
    "tests/test_delete.py::test_delete",
    "tests/test_profile.py::test_reject",
    "tests/test_profile.py::test_save",
]
PATHS = ["tests/test_delete.py", "tests/test_profile.py"]


def _failing(*ids, outcome="ASSERTION_FAILURE"):
    return [[item, outcome, "evidence"] for item in ids]


class RedCheckpointTests(unittest.TestCase):
    SPEC = baseline_tests.BaselineTests.SPEC
    strict_exit = True
    setUp_baseline = baseline_tests.BaselineTests.setUp
    _git = baseline_tests.BaselineTests._git
    _use_adapter = baseline_tests.BaselineTests._use_adapter
    _attach = baseline_tests.BaselineTests._attach
    _events = baseline_tests.BaselineTests._events
    _types = baseline_tests.BaselineTests._types
    _write = baseline_tests.BaselineTests._write
    _g0 = baseline_tests.BaselineTests._g0
    _accepted = baseline_tests.BaselineTests._accepted
    _state = baseline_tests.BaselineTests._state
    _rewrite_events = baseline_tests.BaselineTests._rewrite_events
    setUp = author_tests.TestAuthorTests.setUp
    _write_config = author_tests.TestAuthorTests._write_config
    _cli = author_tests.TestAuthorTests._cli
    _fake_agent = author_tests.TestAuthorTests._fake_agent
    _result = author_tests.TestAuthorTests._result
    _agent = author_tests.TestAuthorTests._agent
    _g0_with_author = author_tests.TestAuthorTests._g0_with_author
    _head = author_tests.TestAuthorTests._head
    _g1 = author_tests.TestAuthorTests._g1
    _event = author_tests.TestAuthorTests._event
    _completed = author_tests.TestAuthorTests._completed

    def _red(self, **scenario):
        path = self.marker.with_name(self.marker.name + ".red")
        if scenario:
            path.write_text(json.dumps(scenario), encoding="utf-8")
        else:
            path.unlink(missing_ok=True)

    def _count(self, kind):
        return self._types().count(kind)

    def _read(self, relative):
        return subprocess.run(
            ["git", "show", relative], cwd=self.worktree, check=True, capture_output=True
        ).stdout

    def _status(self):
        return self._git(self.worktree, "status", "--porcelain", "--untracked-files=all")

    def _crash_before_commit(self):
        self._g0_with_author()
        self.base = self._head()
        with patch("factory.red._commit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._g1()
        self.assertEqual(self._types()[-1], "CHECKPOINT_STARTED")
        self.assertEqual(self._head(), self.base)

    def _crash_after_commit(self):
        self._g0_with_author()
        self.base = self._head()
        red = importlib.import_module("factory.red")
        real = red._append_event

        def crash(job_dir, current, job, kind, reason, details):
            if kind == "CHECKPOINT_COMPLETED":
                raise KeyboardInterrupt
            return real(job_dir, current, job, kind, reason, details)

        with patch("factory.red._append_event", side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                self._g1()
        self.assertEqual(self._types()[-1], "CHECKPOINT_STARTED")
        self.committed = self._head()
        self.assertNotEqual(self.committed, self.base)

    def test_red_run_then_checkpoint_commits_exactly_the_approved_files(self):
        self._g0_with_author()
        base = self._head()

        result = self._g1()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._types()[-5:],
            [
                "G1_APPROVED",
                "RED_STARTED",
                "RED_COMPLETED",
                "CHECKPOINT_STARTED",
                "CHECKPOINT_COMPLETED",
            ],
        )
        g1, red_started, red, intent, done = self._events()[-5:]
        self.assertEqual(red["started_seq"], red_started["seq"])
        self.assertEqual(red_started["attempt_id"], red["attempt_id"])
        self.assertEqual(red_started["request_sha256"], red["request_sha256"])
        directory = self.job_dir / "red" / red["attempt_id"]
        request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (request["mode"], request["head_sha"], request["selected_ids"], request["excluded_ids"]),
            ("red", base, IDS, []),
        )
        self.assertEqual(request["manifest_sha256"], g1["manifest_sha256"])
        self.assertTrue(request["manifest_path"].endswith("manifest.json"))
        self.assertEqual(request["request_sha256"], red["request_sha256"])
        self.assertEqual(json.loads(self.marker.read_text(encoding="utf-8"))[:2], ["--mode", "red"])
        report = json.loads((self.job_dir / red["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(
            (red["outcome"], red["g1_seq"], red["base_sha"], report["outcome"], report["diagnostics"]),
            ("RED", g1["seq"], base, "RED", []),
        )
        self.assertEqual([t["outcome"] for t in report["tests"]], ["ASSERTION_FAILURE"] * 3)

        head = self._head()
        self.assertEqual(
            (intent["parent_sha"], intent["paths"], intent["red_attempt_id"]),
            (base, g1["candidate_paths"], red["attempt_id"]),
        )
        self.assertEqual(
            (done["gate_base_sha"], done["checkpoint_sha"], done["parent_sha"], done["intent_seq"]),
            (head, head, base, intent["seq"]),
        )
        self.assertEqual(done["paths"], g1["candidate_paths"])
        self.assertEqual(self._git(self.worktree, "rev-list", "--parents", "-n", "1", "HEAD").split(), [head, base])
        self.assertEqual(
            self._git(self.worktree, "diff", "--name-status", base, "HEAD").split(),
            ["A", PATHS[0], "A", PATHS[1]],
        )
        for path in PATHS:
            self.assertEqual(self._read(f"HEAD:{path}"), author_tests.GOOD_FILES[path])
        self.assertEqual(self._status(), "")
        self.assertEqual(self._state(), "TESTS_RED_OK")
        self.assertFalse((self.job_dir / "tests.json").exists())
        output = json.loads(result.stdout)
        self.assertEqual(output["red"]["outcome"], "RED")
        self.assertEqual(output["checkpoint"]["gate_base_sha"], head)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)
        self.assertNotEqual(self._g1().returncode, 0, "a completed checkpoint is final")
        self.assertEqual(self._count("RED_COMPLETED"), 1)

    def test_non_red_results_block_the_checkpoint_and_may_be_retried(self):
        self._g0_with_author()
        base = self._head()
        cases = {
            "passing test": {"tests": _failing(*IDS[:2]) + [[IDS[2], "PASS", None]]},
            "erroring test": {"tests": _failing(*IDS[:2]) + _failing(IDS[2], outcome="ERROR")},
            "missing test": {"tests": _failing(*IDS[:2])},
            "unapproved test": {"tests": _failing(*IDS, "tests/test_other.py::test_x")},
            "duplicate test": {"tests": _failing(*IDS, IDS[0])},
            "report of another mode": {"report": {"mode": "full"}},
            "foreign manifest hash": {"report": {"manifest_sha256": "0" * 64}},
            "foreign head": {"report": {"head_sha": "1" * 40}},
            "incomplete discovery": {"report": {"discovery_complete": False}},
            "unknown field": {"report": {"extra": 1}},
            "not json": {"raw": "not json"},
            "adapter failure": {"exit_code": 3},
        }
        for index, (name, scenario) in enumerate(cases.items(), start=1):
            with self.subTest(name):
                self._red(**scenario)
                result = self._g1()

                self.assertEqual(result.returncode, 1, result.stderr)
                red = self._event("RED_COMPLETED")
                self.assertEqual((red["outcome"], self._count("RED_COMPLETED")), ("BLOCKED", index))
                report = json.loads((self.job_dir / red["report_path"]).read_text(encoding="utf-8"))
                self.assertEqual(report["outcome"], "BLOCKED")
                self.assertTrue(report["diagnostics"])
                self.assertEqual(json.loads(result.stdout)["red"]["outcome"], "BLOCKED")
                self.assertEqual(self._state(), "TESTS_WRITTEN")
                self.assertEqual(self._head(), base)
                self.assertNotIn("CHECKPOINT_STARTED", self._types())
                self.assertEqual(self._status().count("??"), 2)
        self._red()

        self.assertEqual(self._g1().returncode, 0)
        self.assertEqual(self._state(), "TESTS_RED_OK")
        self.assertEqual(self._count("G1_APPROVED"), 1)
        self.assertEqual(self._count("RED_COMPLETED"), len(cases) + 1)
        self.assertEqual(self._event("RED_COMPLETED")["outcome"], "RED")

    def test_red_blocks_when_the_adapter_changes_the_worktree_or_head(self):
        self._g0_with_author()
        base = self._head()
        self._red(write=str(self.worktree / "README.md"))

        first = self._g1()

        self.assertEqual(first.returncode, 1)
        self.assertEqual(self._event("RED_COMPLETED")["outcome"], "BLOCKED")
        self._git(self.worktree, "checkout", "--quiet", "README.md")
        self._red(commit=True)
        self.assertEqual(self._g1().returncode, 1)
        self.assertEqual(self._event("RED_COMPLETED")["outcome"], "BLOCKED")
        self.assertNotEqual(self._head(), base)

        retry = self._g1()

        self.assertEqual(retry.returncode, 1)
        self.assertEqual(self._count("RED_COMPLETED"), 2)
        self.assertNotIn("CHECKPOINT_STARTED", self._types())
        self.assertEqual(self._state(), "TESTS_WRITTEN")

    def test_red_is_not_started_for_a_changed_candidate(self):
        self._g0_with_author()
        base = self._head()
        self._red(tests=[[IDS[0], "PASS", None]])
        self.assertEqual(self._g1().returncode, 1)
        self._red()
        changes = {
            "edited file": lambda: (self.worktree / PATHS[0]).write_bytes(b"def test_delete():\n    pass\n"),
            "extra file": lambda: (self.worktree / "tests/test_extra.py").write_bytes(b"x\n"),
            "removed file": lambda: (self.worktree / PATHS[0]).unlink(),
            "staged file": lambda: self._git(self.worktree, "add", PATHS[0]),
        }
        for name, change in changes.items():
            with self.subTest(name):
                change()
                result = self._g1()

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self._count("RED_COMPLETED"), 1)
                self.assertEqual(self._state(), "TESTS_WRITTEN")
                self._git(self.worktree, "reset", "--quiet")
                (self.worktree / PATHS[0]).write_bytes(author_tests.GOOD_FILES[PATHS[0]])
                (self.worktree / "tests/test_extra.py").unlink(missing_ok=True)
        self.assertEqual(self._head(), base)
        self.assertEqual(self._g1().returncode, 0)

    def test_red_requires_the_adapter_of_the_accepted_baseline(self):
        self._g0_with_author()
        self._use_adapter(**baseline_tests.PASSING, note="another revision")

        result = self._g1()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["red"]["outcome"], "NOT_STARTED")
        self.assertEqual(self._types()[-1], "G1_APPROVED")
        self.assertEqual(self._state(), "TESTS_WRITTEN")
        self.assertNotEqual(self._g1().returncode, 0)
        self.assertEqual(self._count("RED_COMPLETED"), 0)

    def test_unresolved_red_start_blocks_a_second_adapter_run(self):
        self._g0_with_author()

        with patch("factory.red.run_approved_adapter", side_effect=KeyboardInterrupt) as adapter:
            with self.assertRaises(KeyboardInterrupt):
                self._g1()
            started = self._event("RED_STARTED")
            self.assertEqual(self._count("RED_COMPLETED"), 0)
            before = len(self._events())
            blocked = self._g1()

        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("Operator decision required", blocked.stderr)
        self.assertEqual(adapter.call_count, 1)
        self.assertEqual(len(self._events()), before)
        self.assertEqual(started["attempt_id"], self._event("RED_STARTED")["attempt_id"])

    def test_checkpoint_interrupted_before_the_commit_continues_without_another_red_run(self):
        self._crash_before_commit()
        self.marker.unlink(missing_ok=True)

        result = self._g1()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.marker.exists(), "red must not be repeated")
        self.assertEqual(
            (self._count("RED_COMPLETED"), self._count("CHECKPOINT_STARTED"), self._count("CHECKPOINT_COMPLETED")),
            (1, 1, 1),
        )
        self.assertEqual(self._git(self.worktree, "rev-list", "--count", f"{self.base}..HEAD").strip(), "1")
        self.assertEqual(self._event("CHECKPOINT_COMPLETED")["gate_base_sha"], self._head())
        self.assertEqual(self._status(), "")

    def test_checkpoint_interrupted_after_the_commit_only_appends_the_completion(self):
        self._crash_after_commit()

        result = self._g1()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._head(), self.committed)
        self.assertEqual(self._git(self.worktree, "rev-list", "--count", f"{self.base}..HEAD").strip(), "1")
        done = self._event("CHECKPOINT_COMPLETED")
        self.assertEqual((done["gate_base_sha"], done["parent_sha"]), (self.committed, self.base))
        self.assertEqual(self._count("CHECKPOINT_STARTED"), 1)

    def test_recovery_before_the_commit_refuses_anything_but_the_exact_files(self):
        self._crash_before_commit()
        extra = self.worktree / "tests" / "test_extra.py"
        changes = {
            "extra untracked file": lambda: extra.write_bytes(b"x\n"),
            "extra staged file": lambda: (
                extra.write_bytes(b"x\n"),
                self._git(self.worktree, "add", "tests/test_extra.py"),
            ),
            "tracked edit": lambda: (self.worktree / "README.md").write_bytes(b"changed\n"),
            "edited candidate": lambda: (self.worktree / PATHS[1]).write_bytes(b"changed\n"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                change()
                result = self._g1()

                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self._head(), self.base)
                self.assertNotIn("CHECKPOINT_COMPLETED", self._types())
                self._git(self.worktree, "reset", "--quiet")
                self._git(self.worktree, "checkout", "--quiet", "README.md")
                extra.unlink(missing_ok=True)
                (self.worktree / PATHS[1]).write_bytes(author_tests.GOOD_FILES[PATHS[1]])
        staged = self._cli("job", "status", self.job_id)
        self.assertEqual(staged.returncode, 0)
        self.assertEqual(self._g1().returncode, 0)

    def test_recovery_after_the_commit_refuses_a_wrong_parent_or_extra_path(self):
        self._crash_after_commit()
        self._git(self.worktree, "commit", "--quiet", "--allow-empty", "-m", "on top")

        self.assertEqual(self._g1().returncode, 1)
        self.assertNotIn("CHECKPOINT_COMPLETED", self._types())
        self._git(self.worktree, "reset", "--quiet", "--hard", self.committed)
        (self.worktree / "tests" / "test_extra.py").write_bytes(b"x\n")
        self._git(self.worktree, "add", "tests/test_extra.py")
        self._git(self.worktree, "commit", "--quiet", "--amend", "--no-edit")

        self.assertEqual(self._g1().returncode, 1)
        self.assertNotIn("CHECKPOINT_COMPLETED", self._types())
        self.assertEqual(self._state(), "TESTS_RED_OK")

    def test_initializer_and_plan_require_a_verified_checkpoint(self):
        self._crash_before_commit()
        plan = self._write("plan.json", "{}")
        script = self._write("init.py", "pass\n")

        initialize = self._cli("job", "initialize", self.job_id, "--profile", "test-author")
        prepared = self._cli(
            "job", "prepare", self.job_id, "--stage", "plan", "--path", str(plan),
            "--init-script", str(script), "--approve",
        )
        for result in (initialize, prepared):
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
            self.assertIn("checkpoint", result.stderr)
        self.assertEqual(self._g1().returncode, 0)
        prepared = self._cli(
            "job", "prepare", self.job_id, "--stage", "plan", "--path", str(plan),
            "--init-script", str(script), "--approve",
        )
        self.assertNotEqual(prepared.returncode, 0)
        self.assertNotIn("workflow 2", prepared.stderr)
        initialized = self._cli(
            "job", "initialize", self.job_id, "--profile", "test-author"
        )
        self.assertNotEqual(initialized.returncode, 0)
        self.assertNotIn("workflow 2", initialized.stderr)
        self.assertIn("INITIALIZER_RUN_STARTED", self._types())

    def test_replay_rejects_altered_red_and_checkpoint_evidence(self):
        self._g0_with_author()
        self._g1()
        original = (self.job_dir / "events.jsonl").read_bytes()
        red = self._event("RED_COMPLETED")
        directory = self.job_dir / "red" / red["attempt_id"]

        def event_edits():
            def started_request(events):
                next(e for e in events if e["type"] == "RED_STARTED")[
                    "request_sha256"
                ] = "0" * 64

            def outcome(events):
                next(e for e in events if e["type"] == "RED_COMPLETED")["outcome"] = "BLOCKED"

            def base(events):
                next(e for e in events if e["type"] == "RED_COMPLETED")["base_sha"] = "1" * 40

            def sha(events):
                next(e for e in events if e["type"] == "CHECKPOINT_COMPLETED")["gate_base_sha"] = "1" * 40

            def path_hash(events):
                next(e for e in events if e["type"] == "CHECKPOINT_STARTED")["paths"][0]["sha256"] = "0" * 64

            def parent(events):
                next(e for e in events if e["type"] == "CHECKPOINT_COMPLETED")["parent_sha"] = "1" * 40

            return {
                "started request": started_request,
                "outcome": outcome,
                "base": base,
                "sha": sha,
                "path hash": path_hash,
                "parent": parent,
            }

        for name, edit in event_edits().items():
            with self.subTest(name):
                self._rewrite_events(edit)
                self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
                (self.job_dir / "events.jsonl").write_bytes(original)
        for name in ("request.json", "red-report.json"):
            with self.subTest(name):
                path = directory / name
                content = path.read_bytes()
                path.write_bytes(content + b" ")
                self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
                path.write_bytes(content)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)
