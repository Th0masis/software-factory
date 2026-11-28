import json
import unittest
from unittest.mock import patch

try:
    import test_gate_qualified as qualified
except ImportError:
    from tests import test_gate_qualified as qualified

OLD, FILES = qualified.OLD, qualified.FILES
FAILING = [OLD, "ASSERTION_FAILURE", "other"]
PASSING_OLD = [OLD, "PASS", None]


class GateAttemptLimitTests(unittest.TestCase):
    SPEC = qualified.QualifiedGateTests.SPEC
    strict_exit = True
    for _name in (
        "setUp setUp_baseline _git _use_adapter _attach _events _types _write _g0 _accepted "
        "_state _rewrite_events _failed_baseline _approve _baseline _write_config _cli "
        "_fake_agent _result _agent _g0_with_author _head _g1 _event _completed _approve_plan "
        "_report _commit _planned _scenario _slice _final _run _status_code"
    ).split():
        locals()[_name] = getattr(qualified.QualifiedGateTests, _name)
    del _name

    def _starts(self, kind="GATE_ATTEMPT_STARTED"):
        return [event for event in self._events() if event["type"] == kind]

    def _review(self, *args, reason="reviewed the evidence"):
        return self._cli(
            "job", "gate-review", "approve", self.job_id, *args, "--reason", reason, "--approve"
        )

    def _fail(self, slice_id="s1"):
        return self._slice(slice_id, record=True, old=FAILING)

    def _fail_final(self):
        return self._final(record=True, old=FAILING)

    def _exhaust_slice(self):
        for _ in range(3):
            self.assertEqual(self._fail().returncode, 1)

    def _assert_blocked(self, call):
        self.marker.unlink(missing_ok=True)
        types = self._types()
        result = call()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self._types(), types)
        self.assertFalse(self.marker.exists(), "the adapter must not run")

    def _to_final(self):
        base = self.checkpoint
        for slice_id in ("s1", "s2", "s3"):
            head = self._commit(FILES[slice_id])
            result = self._slice(slice_id, record=True, base=base, old=PASSING_OLD)
            self.assertEqual(result.returncode, 0, result.stderr)
            base = head
        self.assertEqual(self._state(), "GATE")

    def test_three_failed_slice_attempts_block_the_fourth_before_anything_runs(self):
        self._planned()
        self._commit(FILES["s1"])
        self._exhaust_slice()
        self.assertEqual(len(self._starts()), 3)
        self._assert_blocked(lambda: self._fail())
        self._assert_blocked(lambda: self._slice("s1", record=True, old=PASSING_OLD))
        self.assertEqual(self._state(), "BUILDING")

    def test_diagnostic_gates_and_a_pass_do_not_consume_the_batch(self):
        self._planned()
        self._commit(FILES["s1"])
        for _ in range(4):
            self._slice("s1", old=FAILING)
        self.assertEqual(self._starts(), [])
        self.assertEqual(self._fail().returncode, 1)
        self.assertEqual(self._fail().returncode, 1)
        self.assertEqual(self._slice("s1", record=True, old=PASSING_OLD).returncode, 0)
        self.assertEqual(len(self._starts()), 3)

    def test_public_diagnostic_gate_does_not_change_v2_workflow_state(self):
        self._planned()
        self._commit(FILES["s1"])
        marker = self.marker.with_name(self.marker.name + ".slice")
        marker.write_text(
            json.dumps({"tests": [PASSING_OLD, *qualified.PASSING["s1"]]}),
            encoding="utf-8",
        )
        self.marker.unlink(missing_ok=True)
        event_log = (self.job_dir / "events.jsonl").read_bytes()
        snapshot = (self.job_dir / "job.json").read_bytes()

        result = self._cli(
            "job",
            "gate",
            self.job_id,
            "--base",
            self.checkpoint,
            "--mode",
            "fast",
            "--slice",
            "s1",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["verdict"], "PASS")
        self.assertEqual((self.job_dir / "events.jsonl").read_bytes(), event_log)
        self.assertEqual((self.job_dir / "job.json").read_bytes(), snapshot)
        self.assertEqual(self._starts(), [])

    def test_slice_and_final_batches_are_counted_separately(self):
        self._planned()
        base = self.checkpoint
        for slice_id in ("s1", "s2"):
            head = self._commit(FILES[slice_id])
            for _ in range(2):
                self.assertEqual(self._slice(slice_id, record=True, base=base, old=FAILING).returncode, 1)
            self.assertEqual(
                self._slice(slice_id, record=True, base=base, old=PASSING_OLD).returncode, 0
            )
            base = head
        self._commit(FILES["s3"])
        self.assertEqual(self._slice("s3", record=True, base=base, old=PASSING_OLD).returncode, 0)
        for _ in range(3):
            self.assertEqual(self._fail_final().returncode, 1)
        self.assertEqual(self._state(), "GATE")
        self._assert_blocked(lambda: self._fail_final())
        self._assert_blocked(lambda: self._final(record=True, old=PASSING_OLD))

    def test_an_interrupted_started_attempt_consumes_a_slot(self):
        self._planned()
        self._commit(FILES["s1"])
        self.assertEqual(self._fail().returncode, 1)
        with patch("factory.gate2.run_approved_adapter", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self._fail()
        self.assertEqual(len(self._starts()), 2)
        self.assertEqual(len(self._starts("SLICE_GATE_RECORDED")), 1)
        self._assert_blocked(lambda: self._fail())

    def test_review_is_refused_until_the_batch_is_exhausted_and_needs_its_inputs(self):
        self._planned()
        self._commit(FILES["s1"])
        self._assert_blocked(lambda: self._review("--stage", "slice", "--slice", "s1"))
        self.assertEqual(self._fail().returncode, 1)
        self.assertEqual(self._fail().returncode, 1)
        self._assert_blocked(lambda: self._review("--stage", "slice", "--slice", "s1"))
        self.assertEqual(self._fail().returncode, 1)
        for name, call in {
            "slice missing": lambda: self._review("--stage", "slice"),
            "final with slice": lambda: self._review("--stage", "final", "--slice", "s1"),
            "other slice": lambda: self._review("--stage", "slice", "--slice", "s2"),
            "final stage": lambda: self._review("--stage", "final"),
            "blank reason": lambda: self._review("--stage", "slice", "--slice", "s1", reason="  "),
            "no approve": lambda: self._cli(
                "job", "gate-review", "approve", self.job_id, "--stage", "slice",
                "--slice", "s1", "--reason", "ok",
            ),
        }.items():
            with self.subTest(name):
                self._assert_blocked(call)

    def test_review_opens_exactly_one_new_batch_without_running_anything(self):
        self._planned()
        self._commit(FILES["s1"])
        self._exhaust_slice()
        first = [item["attempt_id"] for item in self._starts()]
        self.marker.unlink(missing_ok=True)
        calls = len(self.calls)
        result = self._review("--stage", "slice", "--slice", "s1")
        self.assertEqual(result.returncode, 0, result.stderr)
        event = self._events()[-1]
        self.assertEqual(event["type"], "GATE_REVIEW_APPROVED")
        self.assertEqual(
            (event["gate_type"], event["slice_id"], event["batch"], event["attempt_ids"]),
            ("slice", "s1", 0, first),
        )
        self.assertEqual(event["reason"], "reviewed the evidence")
        self.assertEqual(self._state(), "BUILDING")
        self.assertFalse(self.marker.exists())
        self.assertEqual(len(self.calls), calls)
        self._assert_blocked(lambda: self._review("--stage", "slice", "--slice", "s1"))
        for _ in range(3):
            self.assertEqual(self._fail().returncode, 1)
        self._assert_blocked(lambda: self._fail())
        self.assertEqual(self._review("--stage", "slice", "--slice", "s1").returncode, 0)
        self.assertEqual(self._events()[-1]["batch"], 1)
        self.assertEqual(self._slice("s1", record=True, old=PASSING_OLD).returncode, 0)

    def test_final_review_opens_a_new_batch_that_can_reach_review(self):
        self._planned()
        self._to_final()
        for _ in range(3):
            self.assertEqual(self._fail_final().returncode, 1)
        self.assertEqual(self._review("--stage", "final").returncode, 0)
        self.assertEqual(self._events()[-1]["slice_id"], None)
        self.assertEqual(self._final(record=True).returncode, 0)
        self.assertEqual(self._state(), "REVIEW")

    def test_resume_cannot_bypass_an_exhausted_batch(self):
        self._planned()
        self._commit(FILES["s1"])
        self._exhaust_slice()
        self.assertEqual(self._cli("job", "transition", self.job_id, "NEEDS_HUMAN",
                                   "--reason", "stop").returncode, 0)
        self._cli("job", "resume", self.job_id, "--reason", "continue")
        self._assert_blocked(lambda: self._slice("s1", record=True, old=PASSING_OLD))

    def test_replay_rejects_altered_attempt_evidence(self):
        self._planned()
        self._commit(FILES["s1"])
        self._exhaust_slice()
        self.assertEqual(self._review("--stage", "slice", "--slice", "s1").returncode, 0)
        original = (self.job_dir / "events.jsonl").read_bytes()
        self.assertEqual(self._status_code(), 0)
        starts = [i for i, e in enumerate(self._events()) if e["type"] == "GATE_ATTEMPT_STARTED"]
        records = [i for i, e in enumerate(self._events()) if e["type"] == "SLICE_GATE_RECORDED"]

        def drop(index):
            return lambda events: events.pop(index)

        cases = {
            "start dropped": drop(starts[0]),
            "other attempt": lambda e: e[records[0]].update(attempt_id=e[starts[1]]["attempt_id"]),
            "review attempts": lambda e: e[-1].update(attempt_ids=e[-1]["attempt_ids"][:2]),
            "review batch": lambda e: e[-1].update(batch=1),
            "review reason": lambda e: e[-1].update(reason=""),
            "extra start": lambda e: e.insert(
                len(e), {**e[starts[0]], "seq": e[-1]["seq"] + 1, "attempt_id": "x"}
            ),
        }
        for name, tamper in cases.items():
            with self.subTest(name):
                self._rewrite_events(tamper)
                self.assertEqual(self._status_code(), 2, name)
                (self.job_dir / "events.jsonl").write_bytes(original)

    def test_legacy_journal_inspection_is_read_only_and_unverified(self):
        self._planned()
        self._commit(FILES["s1"])
        self.assertEqual(
            self._slice("s1", record=True, old=PASSING_OLD).returncode, 0
        )

        def remove_starts(events):
            events[:] = [event for event in events if event["type"] != "GATE_ATTEMPT_STARTED"]
            for sequence, event in enumerate(events, start=1):
                event["seq"] = sequence

        self._rewrite_events(remove_starts)
        paths = ("job.json", "features.json", "progress.md", "events.jsonl")
        before = {
            name: (self.job_dir / name).read_bytes() if (self.job_dir / name).exists() else None
            for name in paths
        }

        result = self._cli("job", "journal", "inspect", self.job_id)

        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["status"], "legacy/unverified")
        self.assertTrue(any(event["type"] == "SLICE_GATE_RECORDED" for event in output["events"]))
        self.assertEqual(self._status_code(), 2)
        after = {
            name: (self.job_dir / name).read_bytes() if (self.job_dir / name).exists() else None
            for name in paths
        }
        self.assertEqual(after, before)


if __name__ == "__main__":
    unittest.main()
