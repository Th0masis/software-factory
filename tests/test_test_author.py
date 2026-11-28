import hashlib
import io
import json
import os
import subprocess
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

try:
    import test_baseline as baseline_tests
except ImportError:
    from tests import test_baseline as baseline_tests

from factory.cli import main as cli_main
from factory.runner import RunResult

SCOPE = {
    "schema_version": 2,
    "allowed_paths": ["src/**", "tests/**"],
    "test_paths": ["tests/**"],
}
GOOD_FILES = {
    "tests/test_profile.py": b"def test_save():\n    assert False\n\ndef test_reject():\n    assert False\n",
    "tests/test_delete.py": b"def test_delete():\n    assert False\n",
}
PROFILE = {
    "agent": "test-author",
    "model": "fake-model",
    "effort": "high",
    "context": "default",
    "max_ai_credits": 60,
    "deny_tools": ["shell(git commit)"],
}


def _test(test_id, path, *criteria):
    return {"id": test_id, "path": path, "acceptance_criteria": list(criteria)}


def _good_response():
    return {
        "schema_version": 2,
        "tests": [
            _test("tests/test_profile.py::test_save", "tests/test_profile.py", "AC-001"),
            _test("tests/test_profile.py::test_reject", "tests/test_profile.py", "AC-002"),
            _test("tests/test_delete.py::test_delete", "tests/test_delete.py", "AC-003"),
        ],
    }


def _with_tests(edit):
    response = _good_response()
    edit(response)
    return response


class TestAuthorTests(unittest.TestCase):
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

    def setUp(self):
        self.calls = []
        self.agent_impl = self._agent()
        self.setUp_baseline()
        self.config = {
            "gate": {"timeout_seconds": 10},
            "runner": {"allow_tools": ["read", "write"], "deny_tools": ["shell(git push)"]},
            "test_author_profile": "test-author",
            "profiles": {"test-author": dict(PROFILE)},
        }
        self._write_config()

    def _write_config(self):
        (self.factory_root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")

    def _cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch("factory.cli.Path.cwd", return_value=self.factory_root), patch(
            "factory.runner.run_agent", side_effect=self._fake_agent
        ), redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli_main(list(args))
            except SystemExit as error:
                code = error.code
        return types.SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def _fake_agent(self, role, profile, task_file, cwd, session_name):
        self.calls.append(
            {"role": role, "profile": profile, "cwd": Path(cwd), "task": Path(task_file).read_bytes()}
        )
        return self.agent_impl(Path(cwd))

    def _result(self, outcome="OK", text="", error=None):
        runs = self.job_dir / "runs"
        runs.mkdir(exist_ok=True)
        run_dir = runs / str(len(list(runs.iterdir())) + 1)
        run_dir.mkdir()
        stdout = run_dir / "stdout.jsonl"
        stdout.write_bytes(
            (json.dumps({"type": "assistant.message", "content": text}) + "\n").encode("utf-8")
        )
        (run_dir / "stderr.log").write_bytes(b"")
        (run_dir / "usage.json").write_bytes(b'{"totalNanoAiu": 1, "currentModel": "fake-model"}')
        (run_dir / "session.md").write_bytes(b"session")
        paths = {
            "run_dir": run_dir,
            "stdout": stdout,
            "stderr": run_dir / "stderr.log",
            "usage": run_dir / "usage.json",
            "session": run_dir / "session.md",
        }
        return RunResult(outcome, 0 if outcome == "OK" else None, None, "session-1", paths, error)

    def _agent(self, files=None, response=None, raw=None, outcome="OK", error=None, mutate=None):
        def agent(cwd):
            for relative, content in (GOOD_FILES if files is None else files).items():
                target = cwd / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            if mutate is not None:
                mutate(cwd)
            text = raw if raw is not None else json.dumps(_good_response() if response is None else response)
            return self._result(outcome, text, error)

        return agent

    def _g0_with_author(self, agent=None, **kwargs):
        self._accepted()
        if agent is not None:
            self.agent_impl = agent
        scope = json.dumps(SCOPE)
        return self._g0(scope=scope, **kwargs)

    def _run(self):
        return json.loads(self._g0_stdout)["test_author"]

    def _completed(self):
        return [e for e in self._events() if e["type"] == "TEST_AUTHOR_COMPLETED"][-1]

    def _event(self, kind):
        return [e for e in self._events() if e["type"] == kind][-1]

    def _head(self):
        return self._git(self.worktree, "rev-parse", "HEAD").strip()

    def _author_run(self, event):
        return self.job_dir / "test-author" / event["run_id"]

    def _g1(self, path=None, approve=True):
        if path is None:
            done = [e for e in self._events() if e["type"] == "TEST_AUTHOR_COMPLETED"]
            stored = done[-1]["manifest_path"] if done else None
            path = self.job_dir / stored if stored else self._write("none.json", "{}")
        extra = ["--approve"] if approve else []
        return self._cli("job", "prepare", self.job_id, "--stage", "tests", "--path", str(path), *extra)

    def _restart(self, files, approve=True, name="discard.json"):
        path = self._write(name, json.dumps({"schema_version": 2, "files": files}))
        extra = ["--approve"] if approve else []
        return self._cli(
            "job", "test-author", "restart", self.job_id, "--discard-manifest", str(path), *extra
        )

    def _sha(self, relative):
        return hashlib.sha256((self.worktree / relative).read_bytes()).hexdigest()

    def _discard_list(self, *relatives):
        return [{"path": relative, "sha256": self._sha(relative)} for relative in relatives]

    def test_g0_starts_one_session_and_stores_an_immutable_candidate(self):
        head = self.branch_sha
        result = self._g0_with_author()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._types()[-3:], ["G0_APPROVED", "TEST_AUTHOR_STARTED", "TEST_AUTHOR_COMPLETED"]
        )
        g0, started, completed = self._events()[-3:]
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["role"], "test-author")
        self.assertEqual(self.calls[0]["cwd"].resolve(), self.worktree.resolve())
        self.assertIn(b"AC-003", self.calls[0]["task"])
        self.assertIn(b"tests/**", self.calls[0]["task"])
        run_dir = self._author_run(started)
        self.assertEqual(
            (started["g0_id"], started["base_sha"], started["profile"], started["restart_of"], started["discarded"]),
            (g0["g0_id"], head, "test-author", None, []),
        )
        self.assertEqual(started["task_sha256"], hashlib.sha256(self.calls[0]["task"]).hexdigest())
        self.assertEqual((run_dir / "task.md").read_bytes(), self.calls[0]["task"])
        self.assertEqual(completed["outcome"], "OK")
        self.assertEqual(completed["run_id"], started["run_id"])
        manifest_bytes = (self.job_dir / completed["manifest_path"]).read_bytes()
        self.assertEqual(completed["manifest_sha256"], hashlib.sha256(manifest_bytes).hexdigest())
        manifest = json.loads(manifest_bytes)
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(
            [(t["id"], t["path"], t["acceptance_criteria"], t["sha256"]) for t in manifest["tests"]],
            [
                ("tests/test_delete.py::test_delete", "tests/test_delete.py", ["AC-003"], self._sha("tests/test_delete.py")),
                ("tests/test_profile.py::test_reject", "tests/test_profile.py", ["AC-002"], self._sha("tests/test_profile.py")),
                ("tests/test_profile.py::test_save", "tests/test_profile.py", ["AC-001"], self._sha("tests/test_profile.py")),
            ],
        )
        diff = (self.job_dir / completed["diff_path"]).read_bytes()
        self.assertEqual(completed["diff_sha256"], hashlib.sha256(diff).hexdigest())
        self.assertIn(b"+def test_delete", diff)
        self.assertEqual(completed["run_dir"], "runs/1")
        self.assertEqual(sorted(completed["artifacts"]), ["session", "stderr", "stdout", "usage"])
        self.assertEqual(json.loads(result.stdout)["test_author"]["outcome"], "OK")
        self.assertEqual(self._state(), "SPEC_APPROVED")
        self.assertEqual(self._head(), head)
        self.assertFalse((self.worktree / ".factory" / "task.md").exists())
        self.assertTrue((self.worktree / "tests" / "test_profile.py").is_file())

    def test_g1_pins_the_exact_candidate_bytes_and_enters_tests_written(self):
        self._g0_with_author()
        completed = self._completed()

        self.assertEqual(self._g1(approve=False).returncode, 2)
        self.assertEqual(self._state(), "SPEC_APPROVED")
        result = self._g1()

        self.assertEqual(result.returncode, 0, result.stderr)
        g0 = [e for e in self._events() if e["type"] == "G0_APPROVED"][-1]
        event = self._event("G1_APPROVED")
        self.assertEqual(event["type"], "G1_APPROVED")
        self.assertEqual(
            (event["g0_id"], event["run_id"], event["manifest_path"], event["manifest_sha256"],
             event["diff_path"], event["diff_sha256"], event["job_base_sha"],
             event["baseline_attempt_id"], event["baseline_report_sha256"]),
            (g0["g0_id"], completed["run_id"], completed["manifest_path"], completed["manifest_sha256"],
             completed["diff_path"], completed["diff_sha256"], g0["job_base_sha"],
             g0["baseline_attempt_id"], g0["baseline_report_sha256"]),
        )
        self.assertEqual(
            event["candidate_paths"],
            [
                {"path": "tests/test_delete.py", "sha256": self._sha("tests/test_delete.py")},
                {"path": "tests/test_profile.py", "sha256": self._sha("tests/test_profile.py")},
            ],
        )
        self.assertEqual(event["protected_matches"], [])
        self.assertTrue(event["actor"])
        self.assertEqual(json.loads(result.stdout)["job"]["state"], "TESTS_RED_OK")
        self.assertEqual(self._state(), "TESTS_RED_OK")
        self.assertNotEqual(self._g1().returncode, 0, "G1 must not be approved twice")
        self.assertEqual(self._types().count("G1_APPROVED"), 1)
        self.assertEqual(len(self.calls), 1)

    def test_g1_accepts_only_the_factory_generated_manifest(self):
        self._g0_with_author()
        stored = json.loads((self.job_dir / self._completed()["manifest_path"]).read_text(encoding="utf-8"))
        reformatted = self._write("manifest.json", json.dumps(stored))
        stored["tests"][0]["acceptance_criteria"] = ["AC-001"]
        altered = self._write("altered.json", json.dumps(stored, indent=2, sort_keys=True) + "\n")

        for path in (reformatted, altered, self.temp_root / "missing.json"):
            with self.subTest(path.name):
                result = self._g1(path)
                self.assertEqual(result.returncode, 2, result.stderr)
        self.assertNotIn("G1_APPROVED", self._types())
        self.assertEqual(self._state(), "SPEC_APPROVED")

    def test_g1_refuses_a_candidate_that_changed_after_the_session(self):
        self._g0_with_author()
        changes = {
            "edited file": lambda: (self.worktree / "tests/test_delete.py").write_bytes(b"def test_delete():\n    pass\n"),
            "extra file": lambda: (self.worktree / "tests/test_extra.py").write_bytes(b"x\n"),
            "removed file": lambda: (self.worktree / "tests/test_delete.py").unlink(),
            "staged file": lambda: self._git(self.worktree, "add", "tests/test_delete.py"),
        }
        for name, change in changes.items():
            with self.subTest(name):
                change()
                result = self._g1()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn("G1_APPROVED", self._types())
                self.assertEqual(self._state(), "SPEC_APPROVED")
                self._git(self.worktree, "reset", "--quiet")
                (self.worktree / "tests/test_delete.py").write_bytes(GOOD_FILES["tests/test_delete.py"])
                (self.worktree / "tests/test_extra.py").unlink(missing_ok=True)
        self.assertEqual(self._g1().returncode, 0)

    def test_g1_refuses_a_moved_head(self):
        self._g0_with_author()
        self._git(self.worktree, "add", "tests")
        self._git(self.worktree, "commit", "--quiet", "-m", "authored tests")

        result = self._g1()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("G1_APPROVED", self._types())

    def test_session_without_a_configured_profile_is_not_started_but_g0_remains(self):
        del self.config["test_author_profile"]
        self._write_config()

        result = self._g0_with_author()

        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["test_author"]["outcome"], "NOT_STARTED")
        self.assertEqual(self._types()[-1], "G0_APPROVED")
        self.assertEqual(self.calls, [])
        self.assertEqual(self._state(), "SPEC_APPROVED")
        self.assertNotEqual(self._g1().returncode, 0)

    def test_profile_must_deny_commits(self):
        self.config["profiles"]["test-author"]["deny_tools"] = []
        self._write_config()

        result = self._g0_with_author()

        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["test_author"]["outcome"], "NOT_STARTED")
        self.assertEqual(self.calls, [])
        self.assertEqual(self._types()[-1], "G0_APPROVED")

    def test_higher_level_commit_deny_satisfies_effective_policy(self):
        self.config["profiles"]["test-author"]["deny_tools"] = []
        self.config["runner"]["deny_tools"].append("shell(git commit)")
        self._write_config()

        result = self._g0_with_author()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls), 1)

    def test_existing_task_file_blocks_the_session_and_stays_untouched(self):
        del self.config["test_author_profile"]
        self._write_config()
        self._g0_with_author()
        self.config["test_author_profile"] = "test-author"
        self._write_config()
        (self.worktree / ".factory" / "task.md").write_bytes(b"someone else\n")

        result = self._restart([])

        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.calls, [])
        self.assertEqual((self.worktree / ".factory" / "task.md").read_bytes(), b"someone else\n")
        self.assertEqual(self._types()[-1], "G0_APPROVED")

    def test_session_that_rewrites_its_task_file_is_rejected_and_the_file_kept(self):
        def rewrite(cwd):
            (cwd / ".factory" / "task.md").write_bytes(b"changed\n")

        result = self._g0_with_author(self._agent(mutate=rewrite))

        self.assertEqual(result.returncode, 1)
        self.assertEqual(self._completed()["outcome"], "REJECTED")
        self.assertIsNone(self._completed()["manifest_path"])
        self.assertEqual((self.worktree / ".factory" / "task.md").read_bytes(), b"changed\n")

    def test_runner_failures_are_recorded_and_never_retried(self):
        for outcome in ("ERROR", "TIMEOUT", "BUDGET"):
            with self.subTest(outcome):
                self.setUp()
                result = self._g0_with_author(self._agent(outcome=outcome, error=f"{outcome} happened"))

                self.assertEqual(result.returncode, 1)
                completed = self._completed()
                self.assertEqual(completed["outcome"], outcome)
                self.assertIn(f"{outcome} happened", completed["reason"])
                self.assertIsNone(completed["manifest_path"])
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 1)
                self.assertEqual(self._state(), "SPEC_APPROVED")
                self.assertNotEqual(self._g1().returncode, 0)
                self.assertFalse((self.worktree / ".factory" / "task.md").exists())

    def test_interrupted_session_leaves_only_a_started_event_and_removes_the_task(self):
        def interrupt(cwd):
            (cwd / "tests").mkdir()
            (cwd / "tests" / "test_partial.py").write_bytes(b"partial\n")
            raise KeyboardInterrupt

        self._accepted()
        self.agent_impl = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self._g0(scope=json.dumps(SCOPE))

        self.assertEqual(self._types()[-2:], ["G0_APPROVED", "TEST_AUTHOR_STARTED"])
        self.assertFalse((self.worktree / ".factory" / "task.md").exists())
        self.assertEqual(self._state(), "SPEC_APPROVED")
        self.assertEqual(self._restart([]).returncode, 1, "leftovers must block the restart")
        self.assertEqual(len(self.calls), 1)

        self.agent_impl = self._agent()
        restarted = self._restart(self._discard_list("tests/test_partial.py"))

        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        started = [e for e in self._events() if e["type"] == "TEST_AUTHOR_STARTED"]
        self.assertEqual(len(started), 2)
        self.assertEqual(started[1]["restart_of"], started[0]["run_id"])
        self.assertEqual([item["path"] for item in started[1]["discarded"]], ["tests/test_partial.py"])
        self.assertFalse((self.worktree / "tests" / "test_partial.py").exists())
        self.assertEqual(self._completed()["outcome"], "OK")

    def test_restart_revalidates_head_and_environment_before_discard(self):
        self._g0_with_author(self._agent(outcome="ERROR", error="interrupted"))
        listed = self._discard_list("tests/test_profile.py", "tests/test_delete.py")
        (self.worktree / "README.md").write_bytes(b"changed after G0\n")
        self._git(self.worktree, "add", "README.md")
        self._git(self.worktree, "commit", "--quiet", "-m", "move head after G0")

        result = self._restart(listed)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HEAD, adapter or environment changed", result.stderr)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue((self.worktree / "tests/test_profile.py").is_file())

        self._git(self.worktree, "reset", "--quiet", "--hard", self.branch_sha)
        self._use_adapter(note="changed after G0")
        result = self._restart(listed)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("HEAD, adapter or environment changed", result.stderr)
        self.assertEqual(len(self.calls), 1)

    def test_restart_treats_absent_manifest_file_as_already_discarded(self):
        self._g0_with_author(self._agent(outcome="ERROR", error="interrupted"))
        listed = self._discard_list("tests/test_profile.py", "tests/test_delete.py")
        profile_path = self.worktree / "tests/test_profile.py"
        profile_path.unlink()
        observed = []

        def verify_absence(cwd):
            observed.append(not profile_path.exists())
            return self._result("ERROR", error="stop after checking the absent path")

        self.agent_impl = verify_absence

        result = self._restart(listed)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(observed, [True])
        self.assertFalse(profile_path.exists())
        self.assertEqual(len(self.calls), 2)

    def test_failed_new_baseline_attempt_invalidates_existing_g0(self):
        self._g0_with_author(self._agent(files={}))
        self._use_adapter(exit_code=3)

        result = self._cli("job", "baseline", "run", self.job_id)

        self.assertEqual(result.returncode, 1)
        self.assertEqual(self._types()[-2:], ["BASELINE_STARTED", "BASELINE_COMPLETED"])
        self.assertEqual(self._restart([]).returncode, 1)
        self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 1)

    def test_interrupted_new_baseline_attempt_invalidates_existing_g0(self):
        self._g0_with_author(self._agent(files={}))

        with patch("factory.baseline.run_approved_adapter", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                from factory.baseline import run_baseline

                run_baseline(self.factory_root, self.job_id)

        self.assertEqual(self._types()[-1], "BASELINE_STARTED")
        self.assertEqual(self._restart([]).returncode, 1)
        self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 1)

    def test_restart_discards_only_the_reviewed_new_files(self):
        self._g0_with_author(self._agent(outcome="ERROR", error="agent crashed"))
        self.assertEqual(len(self.calls), 1)
        self.agent_impl = self._agent()
        good = self._discard_list("tests/test_profile.py", "tests/test_delete.py")

        self.assertEqual(self._restart(good, approve=False).returncode, 2)
        self.assertEqual(len(self.calls), 1)

        wrong_hash = [{"path": good[0]["path"], "sha256": "0" * 64}, good[1]]
        self.assertEqual(self._restart(wrong_hash).returncode, 1)
        self.assertEqual(self._restart(good[:1]).returncode, 1, "an unlisted leftover blocks the restart")
        self.assertTrue((self.worktree / "tests/test_profile.py").is_file())
        self.assertTrue((self.worktree / "tests/test_delete.py").is_file())
        self.assertEqual(len(self.calls), 1)

        result = self._restart(good)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self._completed()["outcome"], "OK")
        self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 2)
        self.assertEqual(self._head(), self.branch_sha)

    def test_restart_refuses_unsafe_discard_requests(self):
        def leave_files(cwd):
            (cwd / "src").mkdir()
            (cwd / "src" / "app.py").write_bytes(b"app\n")
            (cwd / "README.md").write_bytes(b"changed\n")

        self._g0_with_author(self._agent(mutate=leave_files))
        self.assertEqual(self._completed()["outcome"], "REJECTED")
        self.agent_impl = self._agent()
        cases = {
            "existing tracked file": self._discard_list("README.md"),
            "outside test scope": self._discard_list("src/app.py"),
            "path escape": [{"path": "../outside.txt", "sha256": "0" * 64}],
            "unsafe path": [{"path": "tests/../README.md", "sha256": "0" * 64}],
            "git metadata": [{"path": ".git/config", "sha256": "0" * 64}],
        }
        for name, files in cases.items():
            with self.subTest(name):
                self.assertNotEqual(self._restart(files).returncode, 0)
        self.assertEqual((self.worktree / "README.md").read_bytes(), b"changed\n")
        self.assertTrue((self.worktree / "src" / "app.py").is_file())
        self.assertTrue((self.worktree / "tests" / "test_profile.py").is_file())
        self.assertEqual(len(self.calls), 1)
        malformed = self._write("bad.json", json.dumps({"schema_version": 2, "files": [], "extra": 1}))
        self.assertEqual(
            self._cli(
                "job", "test-author", "restart", self.job_id, "--discard-manifest", str(malformed), "--approve"
            ).returncode,
            2,
        )

    def test_interrupted_discard_can_be_repeated_with_the_same_manifest(self):
        self._g0_with_author(self._agent(outcome="ERROR", error="agent crashed"))
        self.agent_impl = self._agent()
        listing = self._discard_list("tests/test_delete.py", "tests/test_profile.py")
        removed = []

        def remove_then_interrupt(path):
            path.unlink()
            removed.append(path.name)
            raise KeyboardInterrupt

        with patch("factory.author._remove", side_effect=remove_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._restart(listing)

        self.assertEqual(len(removed), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 1)

        result = self._restart(listing)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls), 2)

    def test_restart_is_refused_after_a_valid_candidate_and_after_g1(self):
        self._g0_with_author()

        self.assertNotEqual(self._restart(self._discard_list("tests/test_delete.py", "tests/test_profile.py")).returncode, 0)
        self.assertEqual(self._g1().returncode, 0)
        self.assertNotEqual(self._restart([]).returncode, 0)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 1)

    def test_restart_may_start_a_session_that_was_never_launched(self):
        del self.config["test_author_profile"]
        self._write_config()
        self._g0_with_author()
        self.config["test_author_profile"] = "test-author"
        self._write_config()

        result = self._restart([])

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._completed()["outcome"], "OK")
        self.assertEqual(len(self.calls), 1)

    def test_replay_rejects_altered_author_evidence(self):
        self._g0_with_author()
        self._g1()
        completed = self._completed()
        manifest = self.job_dir / completed["manifest_path"]
        original = manifest.read_bytes()
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

        manifest.write_bytes(original.replace(b"AC-001", b"AC-002"))
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
        manifest.write_bytes(original)
        task = self._author_run(completed) / "task.md"
        task_bytes = task.read_bytes()
        task.write_bytes(task_bytes + b"x")
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
        task.write_bytes(task_bytes)
        diff = self.job_dir / completed["diff_path"]
        diff_bytes = diff.read_bytes()
        diff.write_bytes(diff_bytes + b"x")
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
        diff.write_bytes(diff_bytes)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

        def tamper(events):
            next(e for e in events if e["type"] == "G1_APPROVED")["candidate_paths"][0]["sha256"] = "0" * 64

        self._rewrite_events(tamper)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)

    def test_replay_rejects_a_g1_without_a_completed_candidate(self):
        self._g0_with_author()
        self._g1()

        def drop_completion(events):
            index = max(i for i, e in enumerate(events) if e["type"] == "TEST_AUTHOR_COMPLETED")
            del events[index]
            for number, event in enumerate(events, start=1):
                event["seq"] = number

        self._rewrite_events(drop_completion)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)

    def test_v2_tests_cannot_be_registered_without_a_candidate(self):
        self._accepted()
        self._g0(scope=json.dumps(SCOPE))
        manifest = self._write(
            "tests.json",
            json.dumps({"schema_version": 1, "tests": [{"id": "t", "path": "tests/t.py"}]}),
        )

        result = self._g1(manifest)

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("G1_APPROVED", self._types())

    def test_protected_pattern_matches_are_disclosed_and_pinned_at_g1(self):
        (self.target / ".factory" / "protected.txt").write_bytes(b"tests/test_delete.py\n")
        self._git(self.target, "add", ".factory/protected.txt")
        self._git(self.target, "commit", "--quiet", "-m", "protect")
        self._git(self.target, "branch", "-f", baseline_tests.BRANCH)

        self._g0_with_author()

        self.assertEqual(self._completed()["outcome"], "OK")
        self.assertEqual(self._g1().returncode, 0)
        self.assertEqual(self._event("G1_APPROVED")["protected_matches"], ["tests/test_delete.py"])

    def _unsafe(name, files=None, mutate=None, response=None, raw=None, keeps_files=True):
        def run(self):
            result = self._g0_with_author(
                self._agent(files=files, mutate=mutate, response=response, raw=raw)
            )

            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertEqual(json.loads(result.stdout)["test_author"]["outcome"], "REJECTED")
            completed = self._completed()
            self.assertEqual(completed["outcome"], "REJECTED")
            self.assertTrue(completed["reason"].strip())
            self.assertEqual(
                (completed["manifest_path"], completed["manifest_sha256"], completed["diff_path"]),
                (None, None, None),
            )
            self.assertEqual([p.name for p in self._author_run(completed).iterdir()], ["task.md"])
            self.assertEqual(self._types().count("TEST_AUTHOR_STARTED"), 1)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self._state(), "SPEC_APPROVED")
            self.assertNotEqual(self._g1().returncode, 0)
            self.assertNotIn("G1_APPROVED", self._types())
            if keeps_files:
                self.assertTrue((self.worktree / "tests" / "test_profile.py").is_file())
            self.assertFalse((self.worktree / ".factory" / "task.md").exists())

        run.__name__ = f"test_rejects_{name}"
        return run

    def _symlink(cwd):
        try:
            os.symlink("README.md", cwd / "tests" / "test_link.py")
        except OSError as error:
            raise unittest.SkipTest(f"symlinks are unavailable: {error}")

    test_rejects_file_outside_test_paths = _unsafe(
        "file_outside_test_paths", files={**GOOD_FILES, "src/app.py": b"app\n"}
    )
    test_rejects_file_outside_every_scope = _unsafe(
        "file_outside_every_scope", files={**GOOD_FILES, "docs/test_doc.py": b"x\n"}
    )
    test_rejects_factory_path = _unsafe(
        "factory_path", files={**GOOD_FILES, ".factory/evil.py": b"x\n"}
    )
    test_rejects_modified_tracked_file = _unsafe(
        "modified_tracked_file", mutate=lambda cwd: (cwd / "README.md").write_bytes(b"changed\n")
    )
    test_rejects_deleted_tracked_file = _unsafe(
        "deleted_tracked_file", mutate=lambda cwd: (cwd / "README.md").unlink()
    )
    test_rejects_staged_candidate = _unsafe(
        "staged_candidate",
        mutate=lambda cwd: subprocess.run(
            ["git", "add", "tests/test_delete.py"], cwd=cwd, check=True, capture_output=True
        ),
    )
    test_rejects_moved_head = _unsafe(
        "moved_head",
        mutate=lambda cwd: (
            subprocess.run(["git", "add", "tests"], cwd=cwd, check=True, capture_output=True),
            subprocess.run(
                ["git", "commit", "--quiet", "-m", "agent commit"], cwd=cwd, check=True, capture_output=True
            ),
        ),
    )
    test_rejects_symlink = _unsafe("symlink", mutate=_symlink)
    test_rejects_empty_candidate = _unsafe("empty_candidate", files={}, keeps_files=False)
    test_rejects_unparseable_answer = _unsafe("unparseable_answer", raw="done, tests are written")
    test_rejects_answer_with_trailing_text = _unsafe(
        "answer_with_trailing_text", raw=json.dumps(_good_response()) + "\nthanks"
    )
    test_rejects_unknown_criterion = _unsafe(
        "unknown_criterion",
        response=_with_tests(lambda r: r["tests"][0].update(acceptance_criteria=["AC-999"])),
    )
    test_rejects_criterion_of_another_feature = _unsafe(
        "criterion_of_another_feature",
        response=_with_tests(lambda r: r["tests"][0].update(acceptance_criteria=["AC-001", "AC-003"])),
    )
    test_rejects_uncovered_criterion = _unsafe(
        "uncovered_criterion", response=_with_tests(lambda r: r["tests"].pop(1))
    )
    test_rejects_empty_criteria = _unsafe(
        "empty_criteria", response=_with_tests(lambda r: r["tests"][0].update(acceptance_criteria=[]))
    )
    test_rejects_extra_field = _unsafe(
        "extra_field", response=_with_tests(lambda r: r["tests"][0].update(sha256="0" * 64))
    )
    test_rejects_extra_top_level_field = _unsafe(
        "extra_top_level_field", response=_with_tests(lambda r: r.update(note="x"))
    )
    test_rejects_duplicate_test_id = _unsafe(
        "duplicate_test_id",
        response=_with_tests(lambda r: r["tests"][1].update(id=r["tests"][0]["id"])),
    )
    test_rejects_path_missing_from_the_diff = _unsafe(
        "path_missing_from_the_diff",
        response=_with_tests(lambda r: r["tests"][0].update(path="tests/test_ghost.py")),
    )
    test_rejects_diff_file_missing_from_the_manifest = _unsafe(
        "diff_file_missing_from_the_manifest", files={**GOOD_FILES, "tests/test_extra.py": b"x\n"}
    )
    test_rejects_wrong_schema_version = _unsafe(
        "wrong_schema_version", response=_with_tests(lambda r: r.update(schema_version=1))
    )
    del _unsafe, _symlink


if __name__ == "__main__":
    unittest.main()
