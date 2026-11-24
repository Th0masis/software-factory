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
