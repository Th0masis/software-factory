import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from factory.adapter import approve_project_checks, propose_project_checks


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
BRANCH = "feature/widget"

ADAPTER_SOURCE = r'''
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

SCENARIO = json.loads(__SCENARIO__)
parser = argparse.ArgumentParser()
parser.add_argument("--mode", required=True)
parser.add_argument("--request", required=True)
args = parser.parse_args()
request = json.loads(Path(args.request).read_text(encoding="utf-8"))
Path(SCENARIO["marker"]).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
if SCENARIO.get("sleep"):
    time.sleep(SCENARIO["sleep"])
if SCENARIO.get("write"):
    Path(SCENARIO["write"]).write_text("mutated\n", encoding="utf-8")
if SCENARIO.get("commit"):
    subprocess.run(
        ["git", "-c", "user.name=x", "-c", "user.email=x@example.invalid",
         "commit", "--allow-empty", "-m", "mutate"],
        check=True, capture_output=True,
    )
tests = []
for test_id, outcome, evidence in SCENARIO.get("tests", []):
    failure = None
    if outcome == "ASSERTION_FAILURE":
        failure = {"category": "assertion", "evidence": evidence}
    elif outcome == "ERROR":
        failure = {"category": "error", "evidence": evidence}
    tests.append({"id": test_id, "check_id": "unit", "outcome": outcome, "failure": failure})
unit_passed = all(item["outcome"] == "PASS" for item in tests)
report = {
    "schema_version": 2,
    "job_id": request["job_id"],
    "attempt_id": request["attempt_id"],
    "mode": request["mode"],
    "head_sha": request["head_sha"],
    "request_sha256": request["request_sha256"],
    "manifest_sha256": None,
    "discovery_complete": True,
    "selected_ids": [],
    "excluded_ids": [],
    "discovered_ids": [item["id"] for item in tests],
    "checks": [
        {"id": "build", "kind": "build",
         "status": SCENARIO.get("build", "PASS"),
         "exit_code": 0 if SCENARIO.get("build", "PASS") == "PASS" else 1},
        {"id": "unit", "kind": "test",
         "status": "PASS" if unit_passed else "FAIL",
         "exit_code": 0 if unit_passed else 1},
    ],
    "tests": tests,
}
report.update(SCENARIO.get("report", {}))
for key in SCENARIO.get("drop", []):
    report.pop(key)
raw = SCENARIO.get("raw")
sys.stdout.write(raw if raw is not None else json.dumps(report))
sys.exit(SCENARIO.get("exit_code", 0))
'''

PASSING = {"tests": [["tests/test_a.py::test_one", "PASS", None]]}


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


class BaselineTests(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp.cleanup)
        self.temp_root = Path(self._temp.name)
        self.factory_root = self.temp_root / "factory-root"
        self.factory_root.mkdir()
        (self.factory_root / "config.json").write_text(
            json.dumps({"gate": {"timeout_seconds": 10}}), encoding="utf-8"
        )
        self.marker = self.temp_root / "adapter.marker"
        self.target = self.temp_root / "target"
        self.target.mkdir()
        self._git(self.target, "init", "--quiet", "--initial-branch=main")
        self._git(self.target, "config", "user.name", "Factory Test")
        self._git(self.target, "config", "user.email", "factory-test@example.invalid")
        (self.target / "README.md").write_text("target\n", encoding="utf-8")
        (self.target / ".factory").mkdir()
        (self.target / ".factory" / "project.json").write_text(
            json.dumps({"project": "test-project", "remote": "origin", "base_branch": "main"}),
            encoding="utf-8",
        )
        self._git(self.target, "add", "README.md", ".factory/project.json")
        self._git(self.target, "commit", "--quiet", "-m", "initial")
        remote = self.temp_root / "remote.git"
        self._git(self.temp_root, "clone", "--quiet", "--bare", str(self.target), str(remote))
        self._git(self.target, "remote", "add", "origin", str(remote))
        self._git(self.target, "fetch", "--quiet", "origin")
        self._git(self.target, "branch", BRANCH)
        self.branch_sha = self._git(self.target, "rev-parse", BRANCH).strip()
        self.env = os.environ.copy()
        existing = self.env.get("PYTHONPATH")
        self.env["PYTHONPATH"] = str(REPOSITORY_ROOT) + (
            os.pathsep + existing if existing else ""
        )
        created = self._cli("job", "new", "--project", str(self.target), "--title", "Widget")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.job_id = json.loads(created.stdout)["job_id"]
        self.job_dir = self.factory_root / "jobs" / self.job_id
        self.worktree = self.factory_root / "worktrees" / "test-project" / self.job_id

    def _git(self, cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
        ).stdout

    def _cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "factory", *args],
            cwd=self.factory_root,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def _use_adapter(self, **scenario):
        scenario.setdefault("marker", str(self.marker))
        proposal = propose_project_checks(self.factory_root, self.target)
        proposal_path = Path(proposal["proposal_path"])
        data = json.loads(proposal_path.read_text(encoding="utf-8"))
        adapter_path = proposal_path.parent / "adapter.py"
        adapter_path.write_text(
            ADAPTER_SOURCE.replace("__SCENARIO__", repr(json.dumps(scenario))),
            encoding="utf-8",
        )
        data["adapter"]["sha256"] = hashlib.sha256(adapter_path.read_bytes()).hexdigest()
        data["config"].update(
            {
                "checks": [
                    {
                        "id": check_id,
                        "kind": kind,
                        "argv": [sys.executable, "-c", "pass"],
                        "required": True,
                        "timeout_seconds": 60,
                        "completed_exit_codes": [0, 1],
                    }
                    for check_id, kind in (("build", "build"), ("unit", "test"))
                ],
                "test_discovery": {"mechanism": "fake complete discovery"},
                "fast_regression_check_ids": ["unit"],
                "environment": {
                    "interpreter": sys.executable,
                    "tools": [],
                    "files": ["README.md"],
                },
            }
        )
        proposal_path.write_text(json.dumps(data), encoding="utf-8")
        approve_project_checks(self.factory_root, self.target, proposal_path, True)

    def _attach(self):
        return self._cli("job", "worktree", "attach", self.job_id, "--branch", BRANCH)

    def _baseline(self):
        self.marker.unlink(missing_ok=True)
        return self._cli("job", "baseline", "run", self.job_id)

    def _events(self):
        return [
            json.loads(line)
            for line in (self.job_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
        ]

    def _report(self, result):
        return json.loads(
            (self.job_dir / json.loads(result.stdout)["baseline"]["report_path"]).read_text(
                encoding="utf-8"
            )
        )

    def _assert_not_accepted(self, result):
        self.assertEqual(result.returncode, 1, result.stderr)
        baseline = json.loads(result.stdout)["baseline"]
        self.assertEqual(baseline["verdict"], "FAIL")
        self.assertFalse(baseline["accepted"])
        self.assertNotIn("BASELINE_ACCEPTED", [event["type"] for event in self._events()])
        return baseline

    def test_attach_with_approved_adapter_runs_full_baseline_automatically(self):
        self._use_adapter(**PASSING)

        result = self._attach()

        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["job"]["state"], "DRAFT_SPEC")
        self.assertEqual(output["job"]["worktree_status"], "attached")
        self.assertEqual(output["baseline"]["verdict"], "PASS")
        self.assertTrue(output["baseline"]["accepted"])
        types = [event["type"] for event in self._events()]
        self.assertEqual(
            types[-4:],
            [
                "WORKTREE_ATTACH_COMPLETED",
                "BASELINE_STARTED",
                "BASELINE_COMPLETED",
                "BASELINE_ACCEPTED",
            ],
        )
        started, completed, accepted = self._events()[-3:]
        attempt_dir = self.job_dir / "gate" / started["attempt_id"]
        request_path = attempt_dir / "request.json"
        self.assertEqual(
            json.loads(self.marker.read_text(encoding="utf-8")),
            ["--mode", "full", "--request", str(request_path)],
        )
        request = json.loads(request_path.read_text(encoding="utf-8"))
        self.assertEqual(
            request,
            {
                "schema_version": 2,
                "job_id": self.job_id,
                "attempt_id": started["attempt_id"],
                "mode": "full",
                "head_sha": self.branch_sha,
                "adapter_sha256": started["adapter_sha256"],
                "selected_ids": [],
                "excluded_ids": [],
                "manifest_path": None,
                "manifest_sha256": None,
                "request_sha256": started["request_sha256"],
            },
        )
        unsigned = {key: value for key, value in request.items() if key != "request_sha256"}
        self.assertEqual(hashlib.sha256(_canonical(unsigned)).hexdigest(), request["request_sha256"])
        environment_bytes = (attempt_dir / "environment.json").read_bytes()
        environment = json.loads(environment_bytes)
        self.assertEqual(
            hashlib.sha256(_canonical(environment)).hexdigest(),
            started["environment_sha256"],
        )
        self.assertEqual(
            environment["files"],
            [{"path": "README.md", "sha256": hashlib.sha256((self.worktree / "README.md").read_bytes()).hexdigest()}],
        )
        self.assertTrue(environment["interpreter"]["version"])
        self.assertEqual(environment["adapter_sha256"], started["adapter_sha256"])
        report_bytes = (self.job_dir / completed["report_path"]).read_bytes()
        self.assertEqual(hashlib.sha256(report_bytes).hexdigest(), completed["report_sha256"])
        report = json.loads(report_bytes)
        self.assertEqual(report["gate_type"], "initial_baseline")
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["candidate_sha"], self.branch_sha)
        self.assertEqual(report["discovery"], {"complete": True, "test_count": 1})
        self.assertEqual([item["id"] for item in report["tests"]], ["tests/test_a.py::test_one"])
        self.assertEqual(
            (accepted["candidate_sha"], accepted["disposition"], accepted["approval_ids"]),
            (self.branch_sha, "PASS", []),
        )
        self.assertEqual(self._git(self.worktree, "status", "--porcelain").strip(), "")
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

    def test_attach_without_approved_adapter_stops_before_any_command(self):
        result = self._attach()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["baseline"]["status"], "NOT_STARTED")
        self.assertFalse((self.job_dir / "gate").exists())
        self.assertFalse(self.marker.exists())
        self.assertEqual(self._events()[-1]["type"], "WORKTREE_ATTACH_COMPLETED")
        explicit = self._baseline()
        self.assertEqual(explicit.returncode, 2)
        self.assertFalse(self.marker.exists())

        self._use_adapter(**PASSING)
        explicit = self._baseline()

        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertTrue(json.loads(explicit.stdout)["baseline"]["accepted"])

    def test_zero_discovered_tests_is_an_explicit_pass(self):
        self._attach()
        self._use_adapter(tests=[])

        result = self._baseline()

        self.assertEqual(result.returncode, 0, result.stderr)
        report = self._report(result)
        self.assertEqual(report["verdict"], "PASS")
        self.assertEqual(report["tests"], [])
        self.assertEqual(report["discovery"], {"complete": True, "test_count": 0})

    def test_failed_build_or_tests_are_preserved_but_not_accepted(self):
        self._attach()
        scenarios = {
            "build": {**PASSING, "build": "FAIL"},
            "assertion": {
                "tests": [["tests/test_a.py::test_one", "ASSERTION_FAILURE", "boom"]]
            },
            "skipped": {"tests": [["tests/test_a.py::test_one", "SKIPPED", None]]},
        }
        for label, scenario in scenarios.items():
            with self.subTest(label):
                self._use_adapter(**scenario)
                baseline = self._assert_not_accepted(self._baseline())
                report = (self.job_dir / baseline["report_path"]).read_text(encoding="utf-8")
                self.assertEqual(json.loads(report)["verdict"], "FAIL")
                self.assertEqual(json.loads(report)["diagnostics"], [])

    def test_incomplete_invalid_or_timed_out_attempts_fail_closed(self):
        self._attach()
        good_test = PASSING["tests"][0]
        scenarios = {
            "timeout": {**PASSING, "sleep": 60},
            "adapter exit": {**PASSING, "exit_code": 3},
            "incomplete discovery": {**PASSING, "report": {"discovery_complete": False}},
            "missing result": {**PASSING, "report": {"discovered_ids": [good_test[0], "x"]}},
            "extra field": {**PASSING, "report": {"extra": 1}},
            "missing field": {**PASSING, "drop": ["tests"]},
            "unknown outcome": {"tests": [[good_test[0], "MAYBE", None]]},
            "other request": {**PASSING, "report": {"request_sha256": "0" * 64}},
            "trailing text": {**PASSING, "raw": "{}\nlog\n"},
            "duplicate key": {
                **PASSING,
                "raw": '{"schema_version": 2, "schema_version": 2}',
            },
            "not json": {**PASSING, "raw": "all tests passed"},
        }
        for label, scenario in scenarios.items():
            with self.subTest(label):
                self._use_adapter(**scenario)
                baseline = self._assert_not_accepted(self._baseline())
                report = json.loads(
                    (self.job_dir / baseline["report_path"]).read_text(encoding="utf-8")
                )
                self.assertTrue(report["diagnostics"])
                self.assertEqual((report["checks"], report["tests"]), ([], []))

    def test_changed_head_or_worktree_invalidates_a_passing_attempt(self):
        self._attach()
        scenarios = {
            "untracked file": {**PASSING, "write": str(self.worktree / "new.txt")},
            "tracked file": {**PASSING, "write": str(self.worktree / "README.md")},
            "new commit": {**PASSING, "commit": True},
        }
        for label, scenario in scenarios.items():
            with self.subTest(label):
                self._use_adapter(**scenario)
                baseline = self._assert_not_accepted(self._baseline())
                report = json.loads(
                    (self.job_dir / baseline["report_path"]).read_text(encoding="utf-8")
                )
                self.assertTrue(report["diagnostics"])
                self.assertEqual(report["verdict"], "FAIL")
                (self.worktree / "new.txt").unlink(missing_ok=True)
                self._git(self.worktree, "checkout", "--", "README.md")

    def test_dirty_worktree_before_the_attempt_runs_nothing(self):
        self._attach()
        (self.worktree / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        self._use_adapter(**PASSING)

        result = self._baseline()

        self.assertEqual(result.returncode, 1)
        self.assertIn("clean", result.stderr)
        self.assertFalse(self.marker.exists())
        self.assertFalse((self.job_dir / "gate").exists())
        self.assertNotIn("BASELINE_STARTED", [event["type"] for event in self._events()])

    def test_replay_rejects_altered_baseline_evidence(self):
        self._use_adapter(**PASSING)
        self.assertEqual(self._attach().returncode, 0)
        started = self._events()[-3]
        attempt_dir = self.job_dir / "gate" / started["attempt_id"]
        for name in ("gate-report.json", "request.json", "environment.json"):
            with self.subTest(name):
                original = (attempt_dir / name).read_bytes()
                (attempt_dir / name).write_bytes(original + b"\n")
                status = self._cli("job", "status", self.job_id)
                self.assertEqual(status.returncode, 2, status.stdout)
                (attempt_dir / name).write_bytes(original)
                self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

    def _failed_baseline(self, *tests):
        self._attach()
        self._use_adapter(tests=[list(test) for test in tests])
        result = self._baseline()
        self.assertEqual(result.returncode, 1, result.stderr)
        return json.loads(result.stdout)["baseline"]["attempt_id"]

    def _approve(self, attempt_id, test_id, reason="known failure", approve=True):
        extra = ["--approve"] if approve else []
        return self._cli(
            "job", "baseline", "approve-exception", self.job_id,
            "--attempt", attempt_id, "--test", test_id, "--reason", reason, *extra,
        )

    def _types(self):
        return [event["type"] for event in self._events()]

    def _rewrite_events(self, edit):
        events = self._events()
        edit(events)
        (self.job_dir / "events.jsonl").write_bytes(
            "".join(json.dumps(event, sort_keys=True) + "\n" for event in events).encode("utf-8")
        )

    def test_exception_over_a_clean_failure_yields_a_qualified_disposition(self):
        self._attach()
        root = json.loads(self._cli("job", "status", self.job_id).stdout)["job"]["worktree_path"]
        evidence = f"expected 1\r\nfailed in {root}\\mod.py\rend"
        normalized = "expected 1\nfailed in <WORKTREE>\\mod.py\nend"
        self._use_adapter(tests=[["tests/test_a.py::test_old", "ASSERTION_FAILURE", evidence]])
        failed = self._baseline()
        attempt_id = json.loads(failed.stdout)["baseline"]["attempt_id"]
        report_sha = json.loads(failed.stdout)["baseline"]["report_sha256"]

        result = self._approve(attempt_id, "tests/test_a.py::test_old", "pre-existing bug 42")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self._types()[-3:], ["BASELINE_COMPLETED", "EXCEPTION_APPROVED", "BASELINE_ACCEPTED"])
        started, completed, approved, accepted = self._events()[-4:]
        self.assertEqual(completed["verdict"], "FAIL")
        self.assertEqual(approved["reason"], "pre-existing bug 42")
        self.assertTrue(approved["actor"])
        self.assertEqual(
            {key: approved[key] for key in (
                "attempt_id", "report_sha256", "candidate_sha", "environment_sha256",
                "test_id", "category",
            )},
            {
                "attempt_id": attempt_id,
                "report_sha256": report_sha,
                "candidate_sha": self.branch_sha,
                "environment_sha256": started["environment_sha256"],
                "test_id": "tests/test_a.py::test_old",
                "category": "assertion",
            },
        )
        self.assertEqual(
            approved["fingerprint"],
            {
                "version": 1,
                "sha256": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
                "evidence": evidence,
                "normalized_evidence": normalized,
            },
        )
        self.assertEqual(
            (accepted["disposition"], accepted["approval_ids"], accepted["report_sha256"]),
            ("PASS_WITH_EXCEPTION", [approved["approval_id"]], report_sha),
        )
        output = json.loads(result.stdout)["exception"]
        self.assertTrue(output["accepted"])
        report = json.loads((self.job_dir / completed["report_path"]).read_bytes())
        self.assertEqual(report["verdict"], "FAIL")
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

    def test_every_failing_test_needs_its_own_approval(self):
        attempt_id = self._failed_baseline(
            ["tests/test_a.py::one", "ASSERTION_FAILURE", "a"],
            ["tests/test_a.py::two", "ASSERTION_FAILURE", "b"],
            ["tests/test_a.py::ok", "PASS", None],
        )

        first = self._approve(attempt_id, "tests/test_a.py::one")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertNotIn("BASELINE_ACCEPTED", self._types())
        self.assertFalse(json.loads(first.stdout)["exception"]["accepted"])
        self.assertEqual(self._approve(attempt_id, "tests/test_a.py::one").returncode, 1)
        second = self._approve(attempt_id, "tests/test_a.py::two")
        self.assertEqual(second.returncode, 0, second.stderr)
        approvals = [e["approval_id"] for e in self._events() if e["type"] == "EXCEPTION_APPROVED"]
        self.assertEqual(self._events()[-1]["approval_ids"], approvals)
        self.assertEqual(len(approvals), 2)

    def test_exception_is_refused_unless_the_attempt_is_a_clean_failure(self):
        failing = ["tests/test_a.py::one", "ASSERTION_FAILURE", "a"]
        scenarios = {
            "pass": {"tests": [["tests/test_a.py::one", "PASS", None]]},
            "build failure": {"tests": [failing], "build": "FAIL"},
            "error": {"tests": [failing, ["tests/test_a.py::two", "ERROR", "import"]]},
            "skipped": {"tests": [failing, ["tests/test_a.py::two", "SKIPPED", None]]},
            "diagnostics": {"tests": [failing], "exit_code": 3},
            "mutation": {"tests": [failing], "write": str(self.worktree / "new.txt")},
            "incomplete discovery": {"tests": [failing], "report": {"discovery_complete": False}},
        }
        self._attach()
        for label, scenario in scenarios.items():
            with self.subTest(label):
                self._use_adapter(**scenario)
                result = self._baseline()
                attempt_id = json.loads(result.stdout)["baseline"]["attempt_id"]
                (self.worktree / "new.txt").unlink(missing_ok=True)
                before = self._types()
                refused = self._approve(attempt_id, "tests/test_a.py::one")
                self.assertEqual(refused.returncode, 1, refused.stdout)
                self.assertEqual(self._types(), before)

    def test_exception_requires_an_existing_failing_test_reason_and_approval_flag(self):
        attempt_id = self._failed_baseline(
            ["tests/test_a.py::one", "ASSERTION_FAILURE", "a"],
            ["tests/test_a.py::ok", "PASS", None],
        )
        before = self._types()
        refused = [
            self._approve(attempt_id, "tests/test_a.py::ok"),
            self._approve(attempt_id, "tests/test_a.py::absent"),
            self._approve("00000000-0000-4000-8000-000000000000", "tests/test_a.py::one"),
            self._approve(attempt_id, "tests/test_a.py::one", approve=False),
            self._approve(attempt_id, "tests/test_a.py::one", reason="  "),
        ]
        self.assertEqual([r.returncode for r in refused], [1, 1, 1, 2, 2])
        self.assertEqual(self._types(), before)

    def test_exception_is_refused_after_head_or_worktree_change(self):
        attempt_id = self._failed_baseline(["tests/test_a.py::one", "ASSERTION_FAILURE", "a"])
        (self.worktree / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        self.assertEqual(self._approve(attempt_id, "tests/test_a.py::one").returncode, 1)
        (self.worktree / "dirty.txt").unlink()
        self._git(
            self.worktree, "-c", "user.name=x", "-c", "user.email=x@example.invalid",
            "commit", "--allow-empty", "--quiet", "-m", "moved",
        )

        refused = self._approve(attempt_id, "tests/test_a.py::one")

        self.assertEqual(refused.returncode, 1)
        self.assertNotIn("EXCEPTION_APPROVED", self._types())

    def test_replay_rejects_altered_exception_evidence(self):
        attempt_id = self._failed_baseline(["tests/test_a.py::one", "ASSERTION_FAILURE", "a"])
        self.assertEqual(self._approve(attempt_id, "tests/test_a.py::one").returncode, 0)
        report = self.job_dir / "gate" / attempt_id / "gate-report.json"

        def edit_approval(change):
            def edit(events):
                change(next(e for e in events if e["type"] == "EXCEPTION_APPROVED"))
            return edit

        def edit_accepted(change):
            def edit(events):
                change(next(e for e in events if e["type"] == "BASELINE_ACCEPTED"))
            return edit

        tampers = {
            "fingerprint": edit_approval(lambda e: e["fingerprint"].update(sha256="0" * 64)),
            "evidence": edit_approval(lambda e: e["fingerprint"].update(evidence="other")),
            "category": edit_approval(lambda e: e.update(category="error")),
            "test": edit_approval(lambda e: e.update(test_id="tests/test_a.py::two")),
            "report hash": edit_approval(lambda e: e.update(report_sha256="0" * 64)),
            "candidate": edit_approval(lambda e: e.update(candidate_sha="0" * 40)),
            "environment": edit_approval(lambda e: e.update(environment_sha256="0" * 64)),
            "extra field": edit_approval(lambda e: e.update(extra=1)),
            "reason": edit_approval(lambda e: e.update(reason="")),
            "unknown approval": edit_accepted(lambda e: e.update(approval_ids=["x"])),
            "no approvals": edit_accepted(lambda e: e.update(approval_ids=[])),
            "pass disposition": edit_accepted(lambda e: e.update(disposition="PASS")),
        }
        original = (self.job_dir / "events.jsonl").read_bytes()
        for label, tamper in tampers.items():
            with self.subTest(label):
                self._rewrite_events(tamper)
                self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
                (self.job_dir / "events.jsonl").write_bytes(original)
                self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)
        report_bytes = report.read_bytes()
        report.write_bytes(report_bytes + b"\n")
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 2)
        report.write_bytes(report_bytes)

    def test_observed_pass_invalidates_the_exception(self):
        attempt_id = self._failed_baseline(["tests/test_a.py::one", "ASSERTION_FAILURE", "a"])
        self.assertEqual(self._approve(attempt_id, "tests/test_a.py::one").returncode, 0)
        approval_id = self._events()[-2]["approval_id"]
        self._use_adapter(tests=[["tests/test_a.py::one", "PASS", None]])

        result = self._baseline()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self._types()[-4:],
            ["BASELINE_STARTED", "BASELINE_COMPLETED", "EXCEPTION_INVALIDATED", "BASELINE_ACCEPTED"],
        )
        completed, invalidated, accepted = self._events()[-3:]
        self.assertEqual(
            {key: invalidated[key] for key in (
                "approval_id", "observed_attempt_id", "observed_report_sha256", "test_id",
            )},
            {
                "approval_id": approval_id,
                "observed_attempt_id": completed["attempt_id"],
                "observed_report_sha256": completed["report_sha256"],
                "test_id": "tests/test_a.py::one",
            },
        )
        self.assertEqual((accepted["disposition"], accepted["approval_ids"]), ("PASS", []))
        self.assertEqual(self._approve(attempt_id, "tests/test_a.py::one").returncode, 1)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

    def test_new_attempt_needs_a_fresh_approval_and_ignores_the_old_one(self):
        first = self._failed_baseline(["tests/test_a.py::one", "ASSERTION_FAILURE", "a"])
        self.assertEqual(self._approve(first, "tests/test_a.py::one").returncode, 0)
        old_id = self._events()[-2]["approval_id"]
        self._use_adapter(tests=[["tests/test_a.py::one", "ASSERTION_FAILURE", "changed"]])
        second = json.loads(self._baseline().stdout)["baseline"]["attempt_id"]
        self.assertNotIn("EXCEPTION_INVALIDATED", self._types())
        self.assertEqual(self._approve(first, "tests/test_a.py::one").returncode, 1)

        result = self._approve(second, "tests/test_a.py::one")

        self.assertEqual(result.returncode, 0, result.stderr)
        accepted = self._events()[-1]
        self.assertEqual(accepted["attempt_id"], second)
        self.assertNotIn(old_id, accepted["approval_ids"])
        self.assertEqual(len(accepted["approval_ids"]), 1)
        self.assertEqual(self._cli("job", "status", self.job_id).returncode, 0)

    def test_historical_m1_jobs_cannot_approve_exceptions(self):
        events_path = self.job_dir / "events.jsonl"
        event = json.loads(events_path.read_text(encoding="utf-8"))
        event.pop("workflow_version")
        events_path.write_text(json.dumps(event, sort_keys=True) + "\n", encoding="utf-8")
        before = events_path.read_bytes()

        result = self._approve("00000000-0000-4000-8000-000000000000", "t")

        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(events_path.read_bytes(), before)

    def test_historical_m1_jobs_have_no_baseline(self):
        events_path = self.job_dir / "events.jsonl"
        event = json.loads(events_path.read_text(encoding="utf-8"))
        event.pop("workflow_version")
        events_path.write_text(json.dumps(event, sort_keys=True) + "\n", encoding="utf-8")
        self._use_adapter(**PASSING)

        result = self._baseline()

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
