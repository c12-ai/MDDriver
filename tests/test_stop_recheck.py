import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mddriver.agv import AgvRejected, AgvStatus
from mddriver.execution import WorkflowExecution
from mddriver.workflow import Navigation, Workflow


def sample(stop=False, code=4, station="LM1", emergency=False, location=1, vx=0):
    return AgvStatus(
        info={"amr_id": "test", "current_map": "map"}, pose={"current_station": station},
        battery={}, emergency={"active": emergency}, block={}, navigation={"task_status": code, "target_id": "LM1"},
        task={}, speed={"is_stop": stop, "vx": vx, "vy": 0, "w": 0}, location_status=location, location_status_text="",
    )


class StopRecheckTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("mddriver.execution.sleep"))
        self.logs = self.enterContext(self.assertLogs("mddriver.workflow", "WARNING"))
        self.execution = WorkflowExecution()
        self.workflow = Workflow()
        self.execution.server = SimpleNamespace(workflow=self.workflow)
        self.execution._workflow_connection = Mock(return_value=(1, 2))

    def check(self, *samples):
        self.execution._workflow_agv_status = Mock(side_effect=samples)
        return self.execution._preflight_vehicle("程序 4")

    def test_requires_consecutive_fresh_stops(self):
        self.workflow.needs_calibration = False
        last = sample(True)
        self.assertIs(self.check(sample(), sample(True), sample(), sample(True), last), last)
        self.assertTrue(self.workflow.needs_calibration)
        self.assertIn("station=LM1", self.logs.output[0])
        self.assertIn("程序 4", self.logs.output[0])

    def test_one_stop_at_deadline_is_insufficient(self):
        with self.assertRaises(AgvRejected):
            self.check(*([sample()] * 4), sample(True))

    def test_rejects_changes_and_unsafe_samples(self):
        for status in (sample(True, emergency=True), sample(True, location=0), sample(True, station="LM2"),
                       sample(True, code=2), sample(True, vx=0.1), sample(True, code=5)):
            with self.subTest(status=status), self.assertRaises(AgvRejected):
                self.check(sample(), status)

    def test_pending_navigation_not_cleared(self):
        self.workflow.navigation = Navigation("LM1", "LM2", (1, 2))
        with self.assertRaises(AgvRejected):
            self.check(sample())
        self.assertIsNotNone(self.workflow.navigation)

    def test_failed_read_is_not_reused(self):
        with self.assertRaises(TimeoutError):
            self.check(sample(), TimeoutError())
