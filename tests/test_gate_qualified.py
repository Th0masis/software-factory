import hashlib
import json
import types
import unittest

try:
    import test_baseline as baseline_tests
    import test_gate_v2 as gate_tests
    import test_test_author as author_tests
except ImportError:
    from tests import test_baseline as baseline_tests
    from tests import test_gate_v2 as gate_tests
    from tests import test_test_author as author_tests

OLD, SAVE, REJECT, DELETE = gate_tests.OLD, gate_tests.SAVE, gate_tests.REJECT, gate_tests.DELETE
LEGACY = "legacy failure"
LEGACY_FAIL = [OLD, "ASSERTION_FAILURE", LEGACY]
PASSING = {
    "s1": [[SAVE, "PASS", None], [REJECT, "NOT_EXECUTED", None], [DELETE, "NOT_EXECUTED", None]],
    "s2": [[SAVE, "PASS", None], [REJECT, "PASS", None], [DELETE, "NOT_EXECUTED", None]],
    "s3": [[SAVE, "PASS", None], [REJECT, "PASS", None], [DELETE, "PASS", None]],
}
FILES = {"s1": "src/profile.py", "s2": "src/validate.py", "s3": "src/delete.py"}


class QualifiedGateTests(unittest.TestCase):
    SPEC = baseline_tests.BaselineTests.SPEC
    strict_exit = True
    setUp = author_tests.TestAuthorTests.setUp
    setUp_baseline = baseline_tests.BaselineTests.setUp
    for _name in (
        "_git _use_adapter _attach _events _types _write _g0 _accepted _state "
        "_rewrite_events _failed_baseline _approve _baseline"
    ).split():
        locals()[_name] = getattr(baseline_tests.BaselineTests, _name)
    for _name in (
        "_write_config _cli _fake_agent _result _agent _g0_with_author _head _g1 _event "
        "_completed"
    ).split():
        locals()[_name] = getattr(author_tests.TestAuthorTests, _name)
    for _name in "_approve_plan _report _commit".split():
        locals()[_name] = getattr(gate_tests.GateV2Tests, _name)
    del _name

    def _planned(self, evidence=LEGACY):
        attempt = self._failed_baseline([OLD, "ASSERTION_FAILURE", evidence])
        self.assertEqual(self._approve(attempt, OLD).returncode, 0)
        self.assertEqual(self._g0(scope=json.dumps(author_tests.SCOPE)).returncode, 0)
        self.assertEqual(self._g1().returncode, 0)
        self.checkpoint = self._head()
        self.marker.unlink(missing_ok=True)
        result = self._approve_plan()
        self.assertEqual(result.returncode, 0, result.stderr)

    def _scenario(self, mode, tests, **extra):
        path = self.marker.with_name(self.marker.name + "." + mode)
        path.write_text(json.dumps({"tests": tests, **extra}), encoding="utf-8")
        self.marker.unlink(missing_ok=True)

    def _slice(self, slice_id, old=None, record=False, base=None, extra_tests=(), **extra):
        old = LEGACY_FAIL if old is None else old
        self._scenario("slice", [old, *PASSING[slice_id], *extra_tests], **extra)
        return self._run("fast", base or self.checkpoint, slice_id, record)

    def _final(self, old=None, record=False, **extra):
        old = LEGACY_FAIL if old is None else old
        tests = [old, *PASSING["s3"]]
        self._scenario("full", tests, **extra)
        return self._run("full", self.checkpoint, None, record)

    def _run(self, mode, base, slice_id=None, record=False):
        from factory.gate import evaluate_gate
        from factory.job import ConfigurationError, FactoryError

        try:
            result = evaluate_gate(
                self.factory_root, self.job_id, base, mode, slice_id, record
            )
        except (ConfigurationError, FactoryError, OSError) as error:
            return types.SimpleNamespace(returncode=2, stdout="", stderr=str(error))
        output = {
            "verdict": result.verdict,
            "report_path": str(result.report_path),
            "report": result.report,
        }
        if result.recorded is not None:
            output["recorded"] = result.recorded
        return types.SimpleNamespace(
            returncode=0 if result.verdict in {"PASS", "PASS_WITH_EXCEPTION"} else 1,
            stdout=json.dumps(output, sort_keys=True),
            stderr="",
        )

    def _status_code(self):
        return self._cli("job", "status", self.job_id).returncode

    def _advance(self, count):
        base = self.checkpoint
        for slice_id in ("s1", "s2", "s3")[:count]:
            head = self._commit(FILES[slice_id])
            result = self._slice(slice_id, record=True, base=base)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            base = head
        return base

    def test_slice_with_a_matching_baseline_exception_is_qualified_and_disclosed(self):
        self._planned()
        events = self._events()

        result = self._slice("s1")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["verdict"], "PASS_WITH_EXCEPTION")
        report = self._report(result)
        self.assertEqual((report["verdict"], report["diagnostics"]), ("PASS_WITH_EXCEPTION", []))
        self.assertEqual(
            {check["id"]: check["status"] for check in report["checks"]},
            {"build": "PASS", "unit": "FAIL"},
        )
        self.assertEqual({t["id"]: t["outcome"] for t in report["tests"]}[OLD], "ASSERTION_FAILURE")
        approved = [e for e in events if e["type"] == "EXCEPTION_APPROVED"][-1]
        digest = hashlib.sha256(LEGACY.encode("utf-8")).hexdigest()
        self.assertEqual(approved["fingerprint"]["sha256"], digest)
        self.assertEqual(
            report["exceptions"],
            [
                {
                    "approval_id": approved["approval_id"],
                    "test_id": OLD,
                    "baseline_attempt_id": approved["attempt_id"],
                    "baseline_report_sha256": approved["report_sha256"],
                    "baseline_fingerprint_sha256": digest,
                    "current_fingerprint_sha256": digest,
                    "baseline_log_path": f"gate/{approved['attempt_id']}/checks.stdout.txt",
                    "current_log_path": f"gate/{report['attempt_id']}/checks.stdout.txt",
                }
            ],
        )
        for key in ("baseline_log_path", "current_log_path"):
            self.assertTrue((self.job_dir / report["exceptions"][0][key]).is_file())
        self.assertEqual(self._events(), events, "a diagnostic Gate stays state-neutral")

    def test_a_passing_run_stays_plain_pass_and_other_failures_are_never_waived(self):
        self._planned()
        report = self._report(self._slice("s1", old=[OLD, "PASS", None]))
        self.assertEqual((report["verdict"], report["exceptions"]), ("PASS", []))

        extra_failure = [["tests/test_new.py::test_new", "ASSERTION_FAILURE", "x"]]
        cases = {
            "changed evidence": (dict(old=[OLD, "ASSERTION_FAILURE", "other"]), "evidence changed"),
            "same text, error outcome": (dict(old=[OLD, "ERROR", LEGACY]), None),
            "new failing test": (dict(extra_tests=extra_failure), None),
            "build failure": (dict(build="FAIL"), None),
            "unexecuted exception test": (dict(old=[OLD, "NOT_EXECUTED", None]), "regression"),
            "skipped exception test": (dict(old=[OLD, "SKIPPED", None]), "regression"),
            "failed adapter": (dict(exit_code=3), "exited"),
        }
        for name, (kwargs, fragment) in cases.items():
            with self.subTest(name):
                result = self._slice("s1", **kwargs)
                self.assertEqual(result.returncode, 1, result.stderr)
                report = self._report(result)
                self.assertEqual((report["verdict"], report["exceptions"]), ("FAIL", []))
                if fragment:
                    self.assertTrue(any(fragment in d for d in report["diagnostics"]), report)

        self._scenario("slice", [LEGACY_FAIL, [SAVE, "ASSERTION_FAILURE", LEGACY], *PASSING["s1"][1:]])
        mixed = self._report(self._run("fast", self.checkpoint, "s1"))
        self.assertEqual((mixed["verdict"], mixed["exceptions"]), ("FAIL", []))

    def test_final_gate_with_a_matching_exception_is_qualified_but_acs_must_pass(self):
        self._planned()
        result = self._final()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = self._report(result)
        self.assertEqual(report["verdict"], "PASS_WITH_EXCEPTION")
        self.assertEqual([item["test_id"] for item in report["exceptions"]], [OLD])
        self.assertEqual([item["status"] for item in report["acceptance_criteria"]], ["PASS"] * 3)
        self.assertEqual(report["baseline_comparison"]["retained_ids"], [OLD])

        failing_ac = [LEGACY_FAIL, PASSING["s3"][0], [REJECT, "ASSERTION_FAILURE", LEGACY], PASSING["s3"][2]]
        for name, tests in {
            "failing AC test": failing_ac,
            "missing exception test": PASSING["s3"],
        }.items():
            with self.subTest(name):
                self._scenario("full", tests)
                result = self._run("full", self.checkpoint)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(self._report(result)["verdict"], "FAIL")

    def test_recorded_gates_track_passed_slices_and_move_building_gate_review(self):
        self._planned()
        self.assertEqual(self._state(), "BUILDING")
        approval = [e for e in self._events() if e["type"] == "EXCEPTION_APPROVED"][-1]
        base = self.checkpoint
        for index, slice_id in enumerate(("s1", "s2", "s3")):
            head = self._commit(FILES[slice_id])
            result = self._slice(slice_id, record=True, base=base)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            event = self._events()[-1]
            report = self._report(result)
            stored = (self.job_dir / event["report_path"]).read_bytes()
            self.assertEqual(
                (
                    event["type"], event["slice_id"], event["verdict"], event["approval_ids"],
                    event["comparison_base_sha"], event["head_sha"], event["gate_base_sha"],
                ),
                (
                    "SLICE_GATE_RECORDED", slice_id, "PASS_WITH_EXCEPTION",
                    [approval["approval_id"]], base, head, self.checkpoint,
                ),
            )
            self.assertEqual(event["attempt_id"], report["attempt_id"])
            self.assertEqual(event["report_sha256"], hashlib.sha256(stored).hexdigest())
            self.assertEqual(self._state(), "GATE" if slice_id == "s3" else "BUILDING")
            self.assertEqual(self._status_code(), 0)
            base = head
        self.assertEqual(
            [kind for kind in self._types() if kind.endswith("_GATE_RECORDED")][-3:],
            ["SLICE_GATE_RECORDED"] * 3,
        )

        result = self._final(record=True)

        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        event = self._events()[-1]
        self.assertEqual(
            (event["type"], event["verdict"], event["slice_id"], event["approval_ids"]),
            ("FINAL_GATE_RECORDED", "PASS_WITH_EXCEPTION", None, [approval["approval_id"]]),
        )
        self.assertEqual(event["head_sha"], self._head())
        self.assertEqual(self._state(), "REVIEW")
        self.assertEqual(self._status_code(), 0)
        self.assertNotEqual(self._final(record=True).returncode, 0, "REVIEW accepts no more records")

    def test_a_plain_pass_is_recorded_as_pass_and_a_failure_does_not_advance(self):
        self._planned()
        head = self._commit(FILES["s1"])

        failed = self._slice("s1", record=True, old=[OLD, "ASSERTION_FAILURE", "other"])
        self.assertEqual(failed.returncode, 1)
        event = self._events()[-1]
        self.assertEqual((event["type"], event["verdict"], event["approval_ids"]), ("SLICE_GATE_RECORDED", "FAIL", []))
        self.assertEqual(self._state(), "BUILDING")

        passed = self._slice("s1", record=True, old=[OLD, "PASS", None])
        self.assertEqual(passed.returncode, 0, passed.stderr)
        event = self._events()[-1]
        self.assertEqual((event["verdict"], event["approval_ids"], event["head_sha"]), ("PASS", [], head))
        self.assertEqual(self._status_code(), 0)
        again = self._slice("s1", record=True, old=[OLD, "PASS", None])
        self.assertNotEqual(again.returncode, 0, "a passed slice cannot be recorded again")

    def test_record_requires_the_next_slice_its_exact_base_a_commit_and_the_right_state(self):
        self._planned()
        self.marker.unlink(missing_ok=True)
        types = self._types()
        head = self._commit(FILES["s2"])
        self.marker.unlink(missing_ok=True)

        refusals = {
            "later slice first": lambda: self._slice("s2", record=True),
            "wrong base": lambda: self._slice("s1", record=True, base=head),
            "final before slices": lambda: self._final(record=True),
        }
        for name, call in refusals.items():
            with self.subTest(name):
                self.assertNotEqual(call().returncode, 0)
                self.assertEqual(self._types(), types)
                self.assertFalse(self.marker.exists(), "the adapter must not run")

        self._git(self.worktree, "reset", "--quiet", "--hard", self.checkpoint)
        self.assertNotEqual(self._slice("s1", record=True).returncode, 0, "no slice commit")
        self.assertEqual(self._types(), types)

    def test_replay_rejects_altered_gate_records(self):
        self._planned()
        self._advance(1)
        original = (self.job_dir / "events.jsonl").read_bytes()
        event = self._events()[-1]
        report_file = self.job_dir / event["report_path"]
        report_original = report_file.read_bytes()
        self.assertEqual(self._status_code(), 0)

        def restore():
            (self.job_dir / "events.jsonl").write_bytes(original)
            report_file.write_bytes(report_original)
            self.assertEqual(self._status_code(), 0)

        def retarget(edit_report):
            report = json.loads(report_original)
            edit_report(report)
            data = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
            report_file.write_bytes(data)
            self._rewrite_events(
                lambda events: events[-1].update(report_sha256=hashlib.sha256(data).hexdigest())
            )

        def fingerprint(report):
            report["exceptions"][0]["current_fingerprint_sha256"] = "0" * 64

        def drop_exception(report):
            report["exceptions"] = []

        def waive_build(report):
            next(c for c in report["checks"] if c["id"] == "build")["status"] = "FAIL"

        def evidence(report):
            next(t for t in report["tests"] if t["id"] == OLD)["failure"]["evidence"] = "other"

        def head(report):
            report["head_sha"] = "1" * 40

        cases = {
            "verdict PASS": lambda: self._rewrite_events(lambda e: e[-1].update(verdict="PASS")),
            "approval ids": lambda: self._rewrite_events(lambda e: e[-1].update(approval_ids=[])),
            "other slice": lambda: self._rewrite_events(lambda e: e[-1].update(slice_id="s2")),
            "state skipped": lambda: self._rewrite_events(
                lambda e: e[-1]["data"].update(state="GATE")
            ),
            "report hash": lambda: report_file.write_bytes(report_original + b" "),
            "fingerprint": lambda: retarget(fingerprint),
            "exception dropped": lambda: retarget(drop_exception),
            "build waived": lambda: retarget(waive_build),
            "evidence changed": lambda: retarget(evidence),
            "head": lambda: retarget(head),
        }
        for name, tamper in cases.items():
            with self.subTest(name):
                tamper()
                self.assertEqual(self._status_code(), 2, name)
                restore()


if __name__ == "__main__":
    unittest.main()
