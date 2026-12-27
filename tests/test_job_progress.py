"""Protocol edge cases independent of any connected robot."""

import unittest
from unittest.mock import Mock, call

from mddriver.job_progress import PROGRAMS, JobProgress, read_snapshot
from mddriver.progress_demo import demo_frames

PASS = {"torque": 1.24, "target_torque": 1.2, "angle": 124, "ok": True, "result": "正常"}
BOARD = PROGRAMS[17]
ACTIVE = BOARD.decode((0, 3))
DONE = BOARD.decode((0, 4))


class ProgressTests(unittest.TestCase):
    def new_job(self):
        return JobProgress(17, "example", BOARD.decode((5, 4)), lambda: None)

    def test_only_configured_group_read_twice_and_low_word_first(self):
        for program, address, raw in ((17, 238, (5, 4)), (15, 232, (3, 1, 2)), (16, 242, (3, 2, 3))):
            client = Mock()
            client.read_holding.return_value = tuple(word for value in raw for word in (value, 0))
            self.assertEqual(read_snapshot(client, program).raw, raw)
            self.assertEqual(client.read_holding.call_args_list, [call(address, 2 * len(raw))] * 2)
        client = Mock()
        client.read_holding.side_effect = [(1, 0, 3, 0), (2, 0, 1, 0)]
        self.assertIsNone(read_snapshot(client, 17))
        for high in (1, 65535):
            client.read_holding.side_effect = None
            client.read_holding.return_value = (0, high, 1, 0)
            self.assertIsNone(read_snapshot(client, 17))

    def test_every_signal_value_and_zero_based_screw(self):
        for pid, total in ((15, 2), (16, 3), (17, 6)):
            spec = PROGRAMS[pid]
            if spec.assembly:
                for phase in range(3):
                    r = spec.decode((phase, 0, 0))
                    self.assertIsNone(r.point)
                    self.assertIsNone(r.action)
                    self.assertEqual(r.part, phase)
            for screw in range(total):
                for action in range(4):
                    raw = (3, screw, action) if spec.assembly else (screw, action + 1)
                    r = spec.decode(raw)
                    self.assertEqual((r.screw, r.point, r.action), (screw, screw + 1, action))
            invalid = (
                [(3, -1, 2), (3, 0, 4), (3, 0, -1), (3, total, 0), (4, 0, 0), (-1, 0, 0), (3, 12)]
                if spec.assembly
                else [(0, 0), (0, 5), (-1, 1), (6, 1)]
            )
            for raw in invalid:
                self.assertIsNone(spec.decode(raw), raw)

    def test_initialization_and_calibration_never_bind_a_screw(self):
        for pid, spec in PROGRAMS.items():
            job = JobProgress(pid, None, None, lambda: None)
            for code, phase in ((10, "initializing"), (102, "skipped"), (102, "skipped")):
                reading = spec.decode((code,) + (10,) * (spec.words // 2 - 1))
                self.assertFalse(job.observe(reading))
                self.assertEqual(job.view["calibration"], phase)
                self.assertIsNone(job.view["point"])
            waiting = (3, 0, 10) if spec.assembly else (0, 10)
            job.observe(spec.decode(waiting))
            self.assertIsNone(job.view["point"])
            start = (3, 0, 0) if spec.assembly else (0, 1)
            job.observe(spec.decode(start))
            self.assertEqual(job.view["point"], 1)
            self.assertEqual(job.view["calibration"], "skipped")
        job = self.new_job()
        job.observe(BOARD.decode((102, 10)))
        self.assertEqual(job.view["calibration"], "unknown")

    def test_pause_invalid_and_missing_feedback_never_imply_a_pass(self):
        job = self.new_job()
        self.assertFalse(job.observe(ACTIVE, paused=True))
        self.assertEqual(job.view["phase"], "paused")
        self.assertTrue(job.observe(ACTIVE))
        self.assertFalse(job.observe(None))
        self.assertEqual(job.view["phase"], "stale")
        self.assertEqual(job.view["io"], [0, 3])
        job.observe(DONE)
        self.assertEqual(job.view["finished"], [1])
        self.assertEqual(job.view["passed"], [])
        self.assertEqual(job.view["phase"], "stale")
        job.observe(DONE, stopped=True)
        self.assertEqual(job.view["phase"], "unknown")

    def test_ignore_previous_run_and_require_current_start_after_unreadable_baseline(self):
        for old in (None, BOARD.decode((5, 4))):
            job = JobProgress(17, "new", old, lambda: None)
            self.assertFalse(job.observe(BOARD.decode((5, 4))))
            self.assertIsNone(job.view["io"])
            job.observe(BOARD.decode((0, 1)))
            self.assertEqual(job.view["io"], [0, 1])
            job.observe(None, stopped=True)
            self.assertEqual(job.view["phase"], "unknown")

    def test_no_double_count_or_reuse_of_previous_ok(self):
        job = self.new_job()
        job.observe(ACTIVE)
        first = job.current
        job.observe(BOARD.decode((0, 3)))
        job.record(first, PASS, True)
        job.observe(ACTIVE)
        self.assertEqual(job.view["passed"], [])
        job.observe(DONE)
        job.observe(DONE)
        self.assertEqual(job.view["passed"], [1])
        saved = job.view
        job.observe(BOARD.decode((0, 3)))
        self.assertEqual(job.view["passed"], [])
        self.assertEqual(saved["passed"], [1])
        job.record(first, PASS, True)
        self.assertEqual(job.view["phase"], "stale")
        job.observe(DONE, stopped=True)
        self.assertEqual(job.view["phase"], "unknown")
        self.assertEqual(len(job.view["attempts"]), 1)

    def test_changed_screw_or_missing_binding_cannot_claim_tool_result(self):
        for binding in (None, ACTIVE):
            job = self.new_job()
            job.observe(ACTIVE)
            job.record(binding, PASS, True)
            job.observe(BOARD.decode((1, 4)))
            job.observe(DONE)
            self.assertEqual(job.view["passed"], [])
            self.assertEqual(job.view["phase"], "stale")

    def test_timeout_overrides_tool_ok(self):
        job = self.new_job()
        job.observe(ACTIVE)
        job.record(ACTIVE, PASS, False)
        job.observe(DONE)
        self.assertFalse(job.view["attempts"][0]["ok"])
        self.assertEqual(job.view["passed"], [])

    def test_demo_values_completion_and_retry(self):
        for pid, total, final in [(15, 2, [3, 1, 3]), (16, 3, [3, 2, 3]), (17, 6, [5, 4])]:
            frames = demo_frames(pid)
            target = 1.4 if pid == 15 else 1.6
            self.assertEqual(frames[0]["target_torque"], target)
            for attempt in frames[-1]["attempts"]:
                self.assertEqual(attempt["target"], target)
                self.assertEqual(attempt["ok"], attempt["torque"] >= target)
            self.assertEqual([f["calibration"] for f in frames[:3]], ["initializing", "calibrating", "completed"])
            self.assertTrue(all(f["point"] is None for f in frames[:3]))
            if pid != 17:
                self.assertEqual([f["io"] for f in frames[3:7]], [[0, 10, 10], [1, 10, 10], [2, 10, 10], [3, 0, 0]])
            ng = next(i for i, f in enumerate(frames) if f["phase"] == "attention")
            self.assertEqual(frames[ng]["driver"]["latest"]["torque"], 0.980)
            self.assertEqual(frames[ng + 1]["driver"]["phase"], "running")
            self.assertTrue(frames[ng + 2]["driver"]["latest"]["ok"])
            self.assertEqual(frames[ng]["passed"], frames[ng + 1]["passed"])
            self.assertEqual(frames[ng]["io"], frames[ng + 2]["io"])
            self.assertEqual(frames[ng + 2]["passed"], list(range(1, total)))
            self.assertEqual(frames[-2]["phase"], "finishing")
            self.assertEqual(frames[-1]["phase"], "completed")
            self.assertEqual(frames[-1]["io"], final)
            self.assertEqual(frames[-1]["passed"], list(range(1, total + 1)))
            self.assertEqual(len(frames[-1]["attempts"]), total + 1)
