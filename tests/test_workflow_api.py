import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import Mock, patch

from mddriver.agv import AgvConfig, AgvController, AgvRejected, sdk_available
from mddriver.config import STATUS_ADDRESS, STATUS_REGISTER_COUNT, Inputs, RobotConfig
from mddriver.execution import WorkflowExecution
from mddriver.modbus import ModbusClient, ModbusError
from mddriver.programs import validate_program
from mddriver.robot import RobotController
from mddriver.web import DeviceService, WebServer
from tests.modbus_peer import FlexivSimulator
from tests.seer_peer import SeerSimulator


class CompletionTimeoutTests(unittest.TestCase):
    def test_only_assembly_programs_get_extended_completion_timeout(self):
        runner = WorkflowExecution()
        runner.server = Mock()
        with patch.object(runner, "_wait_until_program_stops") as wait:
            for pid in range(1, 18):
                with self.subTest(program_id=pid):
                    wait.reset_mock()
                    runner._wait_for_program_completion(pid)
                    wait.assert_called_once_with(f"程序 {pid}", 1000 if pid in (15, 16, 17) else 300)
            wait.reset_mock()
            runner._wait_for_idle()
            wait.assert_called_once_with("IDLE", 120)


@unittest.skipUnless(sdk_available(), "flexiv_amr SDK wheel is not installed")
class WorkflowApiTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("mddriver.modbus.sleep"))
        inputs = Inputs(pause=5, stop=1)
        self.robot = self.enterContext(
            FlexivSimulator(route_index=2, run_seconds=0.4, inputs=inputs, plans_without_route=(1, 2))
        )
        self.vehicle = self.enterContext(SeerSimulator())
        config = RobotConfig(
            host="127.0.0.1", port=self.robot.port, route_index=2, inputs=inputs, exclusive_control_word=True
        )
        agv_config = AgvConfig(host="127.0.0.1", **self.vehicle.ports)
        self.server = self.enterContext(
            WebServer(
                0, RobotController(config), allow_start=True, agv_controller=AgvController(agv_config), managed=True
            )
        )
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.pool = self.enterContext(ThreadPoolExecutor())

        self.robot_revision = self.request("/api/config")[1]["connection_id"]
        self.agv_revision = self.request("/api/agv/config")[1]["connection_id"]
        for path, name in (("/api/connection", "robot_revision"), ("/api/agv/connection", "agv_revision")):
            code, body = self.request(path, {"host": "127.0.0.1", "connection_id": getattr(self, name)})
            self.assertEqual(code, 200, body)
            setattr(self, name, body["config"]["connection_id"])

    def request(self, path, body=None, *, origin=None):
        with_http = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            headers = {"Content-Type": "application/json"}
            if origin is not None:
                headers["Origin"] = origin
            if body is None:
                with_http.request("GET", path)
            else:
                with_http.request("POST", path, json.dumps(body), headers)
            response = with_http.getresponse()
            return response.status, json.loads(response.read())
        finally:
            with_http.close()

    def start(self, program_id, int2=None):
        return self.request(
            "/api/programs/start",
            {"confirmed": True, "connection_id": self.robot_revision, "program_id": program_id, "int2": int2},
        )

    def navigate(self, station, **options):
        return self.request(
            "/api/agv/navigate",
            {"confirmed": True, "connection_id": self.agv_revision, "target_ids": [station], **options},
        )

    def wait_for_navigation(self):
        deadline = monotonic() + 3
        while monotonic() < deadline:
            if any(code == 3051 for code, _ in self.vehicle.model.commands):
                return
            sleep(0.01)
        self.fail("AGV navigation was not sent")

    def arrive(self, station):
        model = self.vehicle.model
        with model._lock:
            model.last_station = model.current_station
            model.current_station = station
            model.task_status = 4
            model.finished_path = [station]
            model.unfinished_path = []
            model.is_stop = True
            model.vx = 0.0

    def wait_for_program(self):
        deadline = monotonic() + 2
        while self.robot.model.running and monotonic() < deadline:
            sleep(0.01)
        self.assertFalse(self.robot.model.running)

    def enqueue(self, kind, **parameters):
        code, body = self.request("/api/tasks", {"kind": kind, "confirmed": True, **parameters})
        self.assertEqual(code, 202, body)
        return body["task"]["id"]

    def queue_snapshot(self):
        code, body = self.request("/api/tasks")
        self.assertEqual(code, 200, body)
        return body

    def robot_control(self, action, **fields):
        return self.request(
            "/api/robot/control", {"action": action, "connection_id": self.robot_revision, "confirmed": True, **fields}
        )

    def test_robot_pause_keeps_queued_task_active_and_stop_cancels_it(self):
        model = self.robot.model
        model.run_seconds = 60
        first = self.enqueue("program", program_id=8, int2=1)
        waiting = self.enqueue("program", program_id=9, int2=1)
        self.wait_for_queue(lambda view: view["active"] and "等待完成反馈" in view["active"]["message"])
        code, result = self.robot_control("set_speed", speed=35)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["outcome"], "acknowledged")
        self.assertEqual(model.holding_writes[22], (35, 0))
        control_word = model.control_word

        code, result = self.robot_control("pause")
        self.assertEqual(code, 200, result)
        self.assertTrue(result["status"]["paused"])
        self.assertFalse(result["status"]["running"])
        self.wait_for_queue(lambda view: view["active"] and "已暂停" in view["active"]["message"])
        self.assertEqual(self.queue_snapshot()["active"]["id"], first)
        self.assertEqual(model.control_word, control_word)
        self.assertEqual(self.robot_control("clear_errors")[0], 409)

        code, result = self.robot_control("stop")
        self.assertEqual(code, 200, result)
        self.assertFalse(result["status"]["paused"])
        view = self.wait_for_queue(lambda view: view["active"] is None)
        self.assertTrue(view["paused"])
        self.assertEqual([task["id"] for task in view["pending"]], [waiting])
        self.assertEqual((view["history"][0]["id"], view["history"][0]["state"]), (first, "cancelled"))
        self.assertEqual([words[0] for addr, words in model.writes if addr == 20], [8])
        self.assertEqual(
            [item for item in model.write_log if item[0] == 0x05],
            [(5, 69, (0,)), (5, 69, (1,)), (5, 69, (0,)), (5, 65, (0,)), (5, 65, (1,)), (5, 65, (0,))],
        )

    def test_robot_clear_errors_verifies_fault_feedback_and_validates_requests(self):
        model = self.robot.model
        self.assertEqual(self.robot_control("stop")[0], 409)
        self.assertEqual(self.robot_control("pause")[0], 409)
        self.assertEqual(self.robot_control("clear_errors", confirmed=False)[0], 400)
        self.assertEqual(self.robot_control("clear_errors", connection_id=self.robot_revision + 1)[0], 409)
        for invalid in (0, 101, True, 1.5, "25"):
            self.assertEqual(self.robot_control("set_speed", speed=invalid)[0], 400)
        self.assertEqual(model.write_log, [])
        model.error = True
        code, result = self.robot_control("clear_errors")
        self.assertEqual(code, 200, result)
        self.assertFalse(result["status"]["fault"])
        self.assertEqual(model.write_log, [(5, 70, (0,)), (5, 70, (1,)), (5, 70, (0,))])

    def test_robot_resume_continues_the_same_task_without_starting_a_new_one(self):
        self.assertEqual(self.robot_control("resume")[0], 409)
        model = self.robot.model
        model.run_seconds = 60
        first = self.enqueue("program", program_id=8, int2=1)
        waiting = self.enqueue("program", program_id=9, int2=1)
        self.wait_for_queue(lambda view: view["active"] and "等待完成反馈" in view["active"]["message"])
        self.assertEqual(self.robot_control("pause")[0], 200)
        self.wait_for_queue(lambda view: view["active"] and "已暂停" in view["active"]["message"])
        self.assertEqual(self.request("/api/tasks/pause", {})[0], 200)

        previous_writes = list(model.write_log)
        code, result = self.robot_control("resume")
        self.assertEqual(code, 200, result)
        self.assertTrue(result["status"]["running"])
        self.assertFalse(result["status"]["paused"])
        self.assertEqual(model.write_log[len(previous_writes) :], [(5, 64, (0,)), (5, 64, (1,)), (5, 64, (0,))])
        self.assertEqual(self.robot_control("resume")[0], 409)
        view = self.queue_snapshot()
        self.assertEqual(view["active"]["id"], first)
        self.assertTrue(view["paused"])

        with model._lock:
            model._running_until = monotonic() - 1
        view = self.wait_for_queue(lambda view: view["active"] is None)
        self.assertEqual((view["history"][0]["id"], view["history"][0]["state"]), (first, "completed"))
        self.assertEqual([task["id"] for task in view["pending"]], [waiting])

    def test_robot_resume_rejects_agv_motion_and_changes_in_station(self):
        model = self.robot.model
        model.run_seconds = 60
        self.enqueue("program", program_id=8, int2=1)
        self.wait_for_queue(lambda view: view["active"] and "等待完成反馈" in view["active"]["message"])
        self.assertEqual(self.robot_control("pause")[0], 200)
        previous_writes = list(model.write_log)
        with self.vehicle.model._lock:
            self.vehicle.model.is_stop = False
            self.vehicle.model.task_status = 2
        self.assertEqual(self.robot_control("resume")[0], 409)
        self.arrive("LM4")
        self.assertEqual(self.robot_control("resume")[0], 409)
        self.assertEqual(model.write_log, previous_writes)
        self.assertTrue(model.paused)

    def test_stop_during_idle_prevents_agv_dispatch(self):
        self.robot.model.run_seconds = 60
        home = self.enqueue("home")
        self.wait_for_queue(lambda view: view["active"] and "等待机械臂 IDLE 完成" in view["active"]["message"])
        code, result = self.robot_control("stop")
        self.assertEqual(code, 200, result)
        view = self.wait_for_queue(lambda view: view["active"] is None)
        self.assertEqual((view["history"][0]["id"], view["history"][0]["state"]), (home, "cancelled"))
        self.assertFalse(any(code in (3051, 3066) for code, _ in self.vehicle.model.commands))

    def recover(self, order, **overrides):
        return self.request(
            "/api/tasks/recover",
            {
                "confirmed": True,
                "expected_order": order,
                "connection_id": self.robot_revision,
                "agv_connection_id": self.agv_revision,
                **overrides,
            },
        )

    def wait_for_queue(self, ready):
        deadline = monotonic() + 6
        while True:
            view = self.queue_snapshot()
            if ready(view):
                return view
            if monotonic() >= deadline:
                self.fail(f"任务队列未达到预期状态：{view}")
            sleep(0.02)

    def test_robot_session_reads_periodically_without_browser_requests(self):
        before = len(self.robot.model.reads)
        deadline = monotonic() + 3.5
        while len(self.robot.model.reads) < before + 2 and monotonic() < deadline:
            sleep(0.02)
        reads = self.robot.model.reads[before:]
        self.assertGreaterEqual(len(reads), 2)
        self.assertEqual(set(reads), {(0x03, STATUS_ADDRESS, STATUS_REGISTER_COUNT)})
        self.assertEqual(self.robot.model.write_log, [])
        self.assertEqual(self.request("/api/disconnect", {"connection_id": self.robot_revision})[0], 200)
        after = len(self.robot.model.reads)
        sleep(1.2)
        self.assertEqual(len(self.robot.model.reads), after)

    def test_queue_orders_cancels_and_pauses_without_interrupting_active_program(self):
        self.robot.model.run_seconds = 1.3
        self.assertEqual(self.queue_snapshot()["pending"], [])
        self.assertEqual(self.request("/api/tasks/pause", {})[0], 200)
        first = self.enqueue("program", program_id=4, int2=1, request_id="first")
        self.assertEqual(first, self.enqueue("program", program_id=4, int2=1, request_id="first"))
        discarded = self.enqueue("program", program_id=5, int2=1)
        last = self.enqueue("program", program_id=8, int2=1)
        before = [first, discarded, last]
        self.assertEqual(
            self.request("/api/tasks/reorder", {"task_ids": [first, last, discarded], "expected_order": before})[0], 200
        )
        self.assertEqual(self.request("/api/tasks/reorder", {"task_ids": before, "expected_order": before})[0], 409)
        self.assertEqual(self.request("/api/tasks/cancel", {"task_id": discarded})[0], 200)
        code, data = self.request(f"/api/tasks/{discarded}")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["task"]["state"], "cancelled")
        self.assertEqual(self.robot.model.write_log, [])
        self.assertEqual(self.request("/api/tasks/resume", {})[0], 200)
        self.wait_for_queue(lambda view: view["active"] and "等待完成反馈" in view["active"]["message"])
        self.assertEqual(self.robot.model.plan_id, 4)
        self.assertEqual(self.start(2)[0], 409)
        self.assertEqual(self.request("/api/tasks/cancel", {"task_id": first})[0], 409)
        self.assertEqual(self.recover([last])[0], 409)
        self.assertEqual(self.request("/api/tasks/pause", {})[0], 200)
        view = self.wait_for_queue(lambda view: view["active"] is None)
        self.assertEqual([task["id"] for task in view["pending"]], [last])
        self.assertEqual(view["history"][0]["id"], first)
        self.assertEqual(view["history"][0]["state"], "completed")
        self.assertEqual(self.request("/api/tasks/resume", {})[0], 200)
        finished = self.wait_for_queue(lambda view: view["active"] is None and not view["pending"])
        self.assertEqual(
            [(task["id"], task["state"]) for task in finished["history"]],
            [(last, "completed"), (first, "completed"), (discarded, "cancelled")],
        )
        self.assertEqual([words[0] for addr, words in self.robot.model.writes if addr == 20], [4, 8])

    def test_recover_stale_navigation_only_after_timeout_and_safe_confirmation(self):
        runner = WorkflowExecution()
        runner.server = self.server
        workflow = self.server.workflow
        trip = workflow.record_navigation("LM1", "LM4", (self.robot_revision, self.agv_revision), None)
        self.assertEqual(self.recover([])[0], 409)
        with patch("mddriver.execution.monotonic", side_effect=[0, 301]), self.assertRaises(TimeoutError):
            runner._wait_for_arrival(trip)
        with self.assertRaisesRegex(AgvRejected, "清空任务并恢复"):
            runner._wait_for_previous_task()
        with self.vehicle.model._lock:
            self.vehicle.model.task_status = 2
        self.assertEqual(self.recover([])[0], 409)
        self.arrive("LM1")
        self.assertEqual(self.recover(["stale"])[0], 409)
        self.assertIs(workflow.navigation, trip)
        writes = list(self.robot.model.write_log)
        self.assertEqual(self.recover([])[0], 200)
        self.assertIsNone(workflow.navigation)
        self.assertTrue(workflow.needs_calibration)
        runner._wait_for_previous_task()
        self.assertEqual(self.robot.model.write_log, writes)

    def test_queue_waits_for_navigation_to_finish_before_starting_program(self):
        driving = self.enqueue("navigate", target_ids=["LM4"])
        program = self.enqueue("program", program_id=3, int2=2)
        self.wait_for_navigation()
        view = self.wait_for_queue(lambda view: view["active"] and "等待 AGV 到达" in view["active"]["message"])
        self.assertEqual(view["active"]["id"], driving)
        self.assertEqual([task["id"] for task in view["pending"]], [program])
        self.assertEqual(self.robot.model.plan_id, 1)
        self.arrive("LM4")
        view = self.wait_for_queue(lambda view: len(view["history"]) == 2)
        self.assertEqual(
            [(task["id"], task["state"]) for task in view["history"]], [(program, "completed"), (driving, "completed")]
        )
        self.assertEqual(self.robot.model.plan_id, 3)
        self.assertTrue(self.robot.model.control_word & (1 << 12))

    def test_home_api_selects_lm6_and_waits_for_arrival(self):
        code, _ = self.request("/api/tasks", {"kind": "home", "confirmed": True, "target_ids": ["LM4"]})
        self.assertEqual(code, 400)
        self.assertEqual(self.request("/api/tasks/pause", {})[0], 200)
        code, receipt = self.request("/api/tasks", {"kind": "home", "confirmed": True})
        self.assertEqual(code, 202, receipt)
        home = receipt["task"]["id"]
        status_url = receipt["status_url"]
        self.assertEqual(status_url, f"/api/tasks/{home}")
        code, data = self.request(status_url)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["task"]["state"], "queued")
        self.assertTrue(data["paused"])
        self.assertEqual(self.request("/api/tasks/resume", {})[0], 200)
        self.wait_for_navigation()
        view = self.queue_snapshot()
        self.assertEqual(view["active"]["id"], home)
        self.assertEqual(view["active"]["parameters"], {"target_ids": ["LM6"]})
        self.assertEqual(self.robot.model.holding_writes[20], (1, 0))
        self.assertEqual(self.vehicle.model.target_id, "LM6")
        self.assertEqual(view["history"], [])
        code, data = self.request(status_url)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["task"]["state"], "running")
        self.assertFalse(data["paused"])

        self.arrive("LM6")
        view = self.wait_for_queue(lambda snapshot: len(snapshot["history"]) == 1)
        self.assertEqual(view["history"][0]["state"], "completed")
        again = self.enqueue("home")
        view = self.wait_for_queue(lambda snapshot: len(snapshot["history"]) == 2)
        self.assertEqual(view["history"][0]["id"], again)
        self.assertEqual(view["history"][0]["state"], "completed")
        self.assertEqual(sum(code == 3051 for code, _ in self.vehicle.model.commands), 1)
        code, data = self.request(status_url)
        self.assertEqual(code, 200, data)
        self.assertEqual(data["task"]["id"], home)
        self.assertEqual(data["task"]["state"], "completed")
        self.assertEqual(self.request("/api/tasks/" + "0" * 32)[0], 404)

    def test_queue_runs_next_program_when_completion_clears_other_feedback(self):
        self.robot.model.clear_feedback_on_finish = True
        first = self.enqueue("program", program_id=8, int2=1)
        second = self.enqueue("program", program_id=9, int2=1)
        view = self.wait_for_queue(lambda snapshot: len(snapshot["history"]) == 2)
        self.assertFalse(view["paused"])
        self.assertEqual(
            [(task["id"], task["state"]) for task in view["history"]], [(second, "completed"), (first, "completed")]
        )
        self.assertEqual([words[0] for addr, words in self.robot.model.writes if addr == 20], [8, 9])
        status = self.request("/api/status")[1]["status"]
        self.assertEqual(status["plan_id"], 0)
        self.assertFalse(status["running"])
        self.assertFalse(status["motor"])
        self.assertFalse(status["request"])

    def test_reader_power_route_supports_off_and_defaults_to_on(self):
        off = self.enqueue("program", program_id=2, int2=0)
        on = self.enqueue("program", program_id=2, request_id="reader-default")
        self.assertEqual(on, self.enqueue("program", program_id=2, int2=1, request_id="reader-default"))
        view = self.wait_for_queue(lambda snapshot: len(snapshot["history"]) == 2)
        self.assertEqual(
            [(task["id"], task["state"], task["parameters"]["int2"]) for task in view["history"]],
            [(on, "completed", 1), (off, "completed", 0)],
        )
        self.assertEqual([words for address, words in self.robot.model.writes if address == 24], [(0, 0), (1, 0)])

        code, result = self.start(2, 0)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["int2"], 0)
        self.assertEqual(self.robot.model.holding_writes[24], (0, 0))
        self.wait_for_program()
        code, result = self.start(2)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["int2"], 1)
        self.assertEqual(self.robot.model.holding_writes[24], (1, 0))

    def test_water_plate_routes(self):
        for program_id in (13, 14):
            for invalid in (None, 11, 19):
                self.assertEqual(self.start(program_id, invalid)[0], 400)
        self.assertEqual(self.robot.model.write_log, [])
        for program_id, number in ((13, 12), (7, 16), (14, 18), (3, 14)):
            if program_id == 3:
                self.arrive("LM4")
            code, result = self.start(program_id, number)
            self.assertEqual(code, 200, result)
            self.assertEqual(self.robot.model.holding_writes[24], (number, 0))
            self.wait_for_program()

    def test_reader_power_routes_to_lm1_before_running(self):
        self.arrive("LM4")
        future = self.pool.submit(self.start, 2, 0)
        self.wait_for_navigation()
        self.assertEqual(self.vehicle.model.target_id, "LM1")
        self.assertEqual(self.robot.model.holding_writes[20], (1, 0))
        self.assertNotIn(24, self.robot.model.holding_writes)
        self.arrive("LM1")
        code, result = future.result(timeout=5)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["int2"], 0)
        self.assertTrue(result["bool12"])
        self.assertEqual(self.robot.model.holding_writes[20], (2, 0))
        self.assertEqual(self.robot.model.holding_writes[24], (0, 0))

    def test_calibration_is_required_on_startup_after_vehicle_moves_and_after_recovery(self):
        for expected in (True, False):
            code, result = self.start(1)
            self.assertEqual(code, 200, result)
            self.assertIs(result["bool12"], expected)
            self.wait_for_program()

        self.arrive("LM4")
        for expected in (True, False):
            code, result = self.start(1)
            self.assertEqual(code, 200, result)
            self.assertIs(result["bool12"], expected)
            self.wait_for_program()

        self.assertEqual(self.recover([])[0], 200)
        code, result = self.start(1)
        self.assertEqual(code, 200, result)
        self.assertIs(result["bool12"], True)

    def test_stopped_robot_with_fault_pauses_queue(self):
        model = self.robot.model
        model.run_seconds = 60
        first = self.enqueue("program", program_id=8, int2=1)
        next_task = self.enqueue("program", program_id=9, int2=1)
        self.wait_for_queue(lambda view: view["active"] and "等待完成反馈" in view["active"]["message"])
        with model._lock:
            model.error = True
            model._running_until = monotonic() - 1
        view = self.wait_for_queue(lambda snapshot: snapshot["paused"])
        self.assertEqual(view["history"][0]["id"], first)
        self.assertEqual(view["history"][0]["state"], "unknown")
        self.assertEqual([task["id"] for task in view["pending"]], [next_task])
        self.assertEqual([words[0] for address, words in model.writes if address == 20], [8])

    def test_queue_holds_remaining_tasks_when_completion_is_unknown(self):
        self.assertEqual(self.request("/api/tasks/pause", {})[0], 200)
        first = self.enqueue("program", program_id=4, int2=1)
        waiting = self.enqueue("program", program_id=5, int2=1)
        with patch(
            "mddriver.task_queue.QueueExecution._wait_for_program_completion", side_effect=TimeoutError("反馈超时")
        ):
            self.assertEqual(self.request("/api/tasks/resume", {})[0], 200)
            view = self.wait_for_queue(lambda view: view["paused"])
        self.assertEqual(view["pause_reason"], "反馈超时")
        self.assertEqual(view["history"][0]["id"], first)
        self.assertEqual(view["history"][0]["state"], "unknown")
        self.assertEqual([task["id"] for task in view["pending"]], [waiting])
        code, data = self.request(f"/api/tasks/{first}")
        self.assertEqual(code, 200, data)
        self.assertEqual(data["task"]["state"], "unknown")
        self.assertTrue(data["paused"])
        self.assertEqual(data["pause_reason"], view["pause_reason"])
        self.assertEqual([words[0] for addr, words in self.robot.model.writes if addr == 20], [4])

    def test_recover_clears_lost_start_lock_and_cancels_waiting_tasks_without_writes(self):
        original_write = ModbusClient.write_holding

        def lose_start_ack(client, address, values):
            original_write(client, address, values)
            if address == 4 and values[0] & 1:
                raise ModbusError("test: lost start response after delivery")

        self.robot.model.run_seconds = 60
        with patch.object(ModbusClient, "write_holding", lose_start_ack):
            self.assertEqual(self.start(4, 1)[0], 502)
        self.assertFalse(self.request("/api/config")[1]["session_connected"])
        self.assertEqual(self.request("/api/tasks/pause", {})[0], 200)
        waiting = self.enqueue("program", program_id=5, int2=1, request_id="cancel-on-recover")
        writes = list(self.robot.model.write_log)
        commands = [entry for entry in self.vehicle.model.commands if entry[0] in (3051, 3066)]

        self.assertEqual(self.recover([waiting], confirmed=False)[0], 400)
        self.assertEqual(self.recover([waiting], agv_connection_id=self.agv_revision + 1)[0], 409)
        self.assertEqual(self.recover([waiting])[0], 409)
        self.assertFalse(self.request("/api/config")[1]["start_allowed"])

        self.robot.model._running_until = monotonic() - 1
        self.robot.model.error = True
        self.assertEqual(self.recover([waiting])[0], 409)
        self.robot.model.error = False
        self.robot.model.program_request = False
        with self.vehicle.model._lock:
            self.vehicle.model.is_stop = False
            self.vehicle.model.task_status = 2
        self.assertEqual(self.recover([waiting])[0], 409)
        with self.vehicle.model._lock:
            self.vehicle.model.is_stop = True
            self.vehicle.model.task_status = 0
        self.assertEqual(self.recover([])[0], 409)
        self.assertEqual([task["id"] for task in self.queue_snapshot()["pending"]], [waiting])
        self.assertFalse(self.request("/api/config")[1]["start_allowed"])

        code, view = self.recover([waiting])
        self.assertEqual(code, 200, view)
        self.assertFalse(view["paused"])
        self.assertIsNone(view["pause_reason"])
        self.assertEqual(view["pending"], [])
        self.assertEqual(view["history"][0]["id"], waiting)
        self.assertEqual(view["history"][0]["state"], "cancelled")
        self.assertIsNone(self.request("/api/tasks/current")[1]["task"])
        self.assertTrue(self.request("/api/config")[1]["start_allowed"])
        self.assertEqual(self.robot.model.write_log, writes)
        self.assertEqual([entry for entry in self.vehicle.model.commands if entry[0] in (3051, 3066)], commands)
        self.assertEqual(waiting, self.enqueue("program", program_id=5, int2=1, request_id="cancel-on-recover"))

        self.robot.model.program_request = True
        self.robot.model.run_seconds = 0.4
        following = self.enqueue("program", program_id=1)
        finished = self.wait_for_queue(lambda snapshot: len(snapshot["history"]) == 2)
        self.assertEqual((finished["history"][0]["id"], finished["history"][0]["state"]), (following, "completed"))
        self.assertEqual(self.robot.model.plan_id, 1)

    def test_routes_to_station_and_writes_calibration_flag(self):
        self.robot.model.clear_feedback_on_finish = True
        future = self.pool.submit(self.start, 3, 2)
        self.wait_for_navigation()
        self.assertEqual(self.robot.model.holding_writes[20], (1, 0))
        self.assertEqual(self.robot.model.plan_id, 0)
        self.assertFalse(self.robot.model.running)
        self.assertEqual(self.start(2)[0], 409)
        for action in ("pause", "resume"):
            code, result = self.request("/api/agv/control", {"connection_id": self.agv_revision, "action": action})
            self.assertEqual(code, 200, result)
        self.arrive("LM4")
        code, result = future.result(timeout=5)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["program_id"], 3)
        self.assertTrue(result["bool12"])
        self.assertEqual(self.robot.model.holding_writes[20], (3, 0))
        self.assertEqual(self.robot.model.holding_writes[24], (2, 0))
        self.assertTrue(self.robot.model.control_word & (1 << 12))
        self.assertEqual(self.navigate("LM1")[0], 409)

        self.wait_for_program()
        code, result = self.start(10, 2)
        self.assertEqual(code, 200, result)
        self.assertFalse(result["bool12"])
        self.assertFalse(self.robot.model.control_word & (1 << 12))
        self.assertEqual(sum(code == 3051 for code, _ in self.vehicle.model.commands), 1)

    def test_rechecks_station_after_navigation_before_target_start(self):
        wait_for_arrival = DeviceService._wait_for_arrival

        def change_station_after_arrival(handler, trip):
            wait_for_arrival(handler, trip)
            model = self.vehicle.model
            with model._lock:
                model.current_station = "LM1"

        with patch.object(DeviceService, "_wait_for_arrival", change_station_after_arrival):
            future = self.pool.submit(self.start, 3, 2)
            self.wait_for_navigation()
            self.arrive("LM4")
            code, result = future.result(timeout=5)

        self.assertEqual(code, 409, result)
        self.assertIn("当前位置为 LM1", result["message"])
        self.assertEqual(self.robot.model.holding_writes[20], (1, 0))

    def test_direct_navigation_adds_idle_and_blocks_robot_while_moving(self):
        self.assertEqual(self.navigate("LM4", max_speed="fast")[0], 400)
        self.assertEqual(self.robot.model.write_log, [])
        code, response = self.navigate("LM4")
        self.assertEqual(code, 200, response)
        self.assertEqual(response["outcome"], "dispatched")
        self.assertEqual(self.robot.model.plan_id, 1)
        self.assertFalse(self.robot.model.running)
        self.assertEqual(self.start(2)[0], 409)
        self.arrive("LM4")
        code, result = self.start(10, 2)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["bool12"])

    def test_idle_timeout_reports_feedback_and_rejects_concurrent_task(self):
        self.robot.model.run_seconds = 20
        waiting = Event()
        release = Event()
        wait_for_idle = DeviceService._wait_for_idle

        def wait_then_timeout(handler):
            waiting.set()
            self.assertTrue(release.wait(3))
            with patch("mddriver.execution.monotonic", side_effect=[0, 121]):
                return wait_for_idle(handler)

        with patch.object(DeviceService, "_wait_for_idle", wait_then_timeout):
            future = self.pool.submit(self.navigate, "LM4")
            try:
                self.assertTrue(waiting.wait(3))
                current = self.request("/api/tasks/current")[1]["task"]
                self.assertIsNone(current["http_status"])
                self.assertIn("等待机械臂 IDLE 完成", current["message"])
                code, rejected = self.start(2)
                self.assertEqual(code, 409, rejected)
                self.assertIn(current["message"], rejected["message"])
            finally:
                release.set()
            code, result = future.result(timeout=5)

        self.assertEqual(code, 504, result)
        self.assertIn("running=1", result["message"])
        self.assertIn("request=0", result["message"])
        current = self.request("/api/tasks/current")[1]["task"]
        self.assertEqual(current["http_status"], 504)
        self.assertEqual(current["message"], result["message"])
        self.assertEqual(self.vehicle.model.commands, [])

    def test_cancel_aborts_automatic_arrival_and_retains_calibration(self):
        future = self.pool.submit(self.start, 3, 1)
        self.wait_for_navigation()
        code, response = self.request("/api/agv/control", {"connection_id": self.agv_revision, "action": "cancel"})
        self.assertEqual(code, 200, response)
        self.assertEqual(future.result(timeout=5)[0], 409)
        self.assertEqual(self.robot.model.plan_id, 1)
        code, response = self.start(2)
        self.assertEqual(code, 200, response)
        self.assertTrue(response["bool12"])

    def test_plate_catalog_matches_program_validation(self):
        programs = self.request("/api/programs")[1]["programs"]
        plates = self.request("/api/plates")[1]["plates"]
        for ids, allowed in (
            ((3, 7, 10), range(1, 19)),
            ((4, 5, 8, 9), range(1, 12)),
            ((6,), range(1, 4)),
            ((11,), range(1, 3)),
            ((13, 14), range(12, 19)),
        ):
            for program_id in ids:
                capability = programs[program_id - 1]["capability"]
                options = [p["int2"] for p in plates if not capability or p[capability] is True]
                self.assertEqual(options, list(allowed), program_id)
                for number in range(1, 19):
                    with self.subTest(program_id=program_id, number=number):
                        if number in allowed:
                            self.assertEqual(validate_program(program_id, number)[1], number)
                        else:
                            with self.assertRaises(ValueError):
                                validate_program(program_id, number)

    def test_transfer_rejects_water_before_dispatch(self):
        for program_id in (4, 5, 8, 9):
            for number in range(12, 19):
                self.assertEqual(self.start(program_id, number)[0], 400)
                body = {"kind": "program", "confirmed": True, "program_id": program_id, "int2": number}
                self.assertEqual(self.request("/api/tasks", body)[0], 400)
        self.assertEqual(self.robot.model.write_log, [])
        self.assertEqual(self.vehicle.model.commands, [])

    def test_catalog_and_program_guards(self):
        catalog = self.request("/api/programs")[1]
        programs = catalog["programs"]
        plates = self.request("/api/plates")[1]["plates"]
        self.assertEqual([program["program_id"] for program in programs], list(range(1, 18)))
        self.assertEqual([p["name"] for p in programs[-3:]], ["电机装配", "导轨装配", "背板锁付"])
        for program in programs[-3:]:
            self.assertEqual(program["station"], "LM1")
            self.assertFalse(program["requires_plate"])
        self.assertEqual(programs[11]["int3_options"], [[1, "开关机拍照"], [2, "stage 放入检测拍照"]])
        self.assertEqual(programs[11]["int3_default"], 1)
        self.assertEqual(catalog["home"], {"kind": "home", "name": "回 Home", "station": "LM6"})
        self.assertEqual(programs[1]["station"], "LM1")
        self.assertEqual(programs[1]["int2_options"], [[0, "关机"], [1, "开机"]])
        self.assertEqual(programs[1]["int2_default"], 1)
        self.assertEqual([plate["int2"] for plate in plates], list(range(1, 19)))
        self.assertEqual([plate["int2"] for plate in plates if plate["rz_rotation"]], list(range(1, 19)))
        self.assertEqual([p["int2"] for p in plates if p["water"]], list(range(12, 19)))
        for invalid in (2, -1, True, "1"):
            self.assertEqual(self.start(2, invalid)[0], 400)
            self.assertEqual(
                self.request("/api/tasks", {"kind": "program", "confirmed": True, "program_id": 2, "int2": invalid})[0],
                400,
            )
        self.assertIsNone(plates[-1]["button"])
        self.assertEqual(self.start(6, 4)[0], 400)
        self.assertEqual(self.start(11, 18)[0], 400)
        self.assertEqual(self.request("/api/start", {})[0], 403)
        self.assertEqual(self.request("/api/agv/navigate", {}, origin="http://example.test")[0], 403)
        self.assertEqual(self.robot.model.write_log, [])
        self.assertEqual(self.vehicle.model.commands, [])
