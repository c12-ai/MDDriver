"""Vision handshake workflows (robot plans 11 and 12), the model API and the preview switch."""

import io
import json
import unittest
import zipfile
from http.client import HTTPConnection
from threading import Thread
from time import monotonic, sleep, time
from unittest.mock import patch

import uvicorn

from mddriver.agv import AgvConfig, AgvController, sdk_available
from mddriver.api_fastapi import create_fastapi_app
from mddriver.config import Inputs, RobotConfig
from mddriver.robot import RobotController
from mddriver.web import WebServer
from tests.fake_cameras import FakeCameraHub
from tests.modbus_peer import FlexivSimulator
from tests.seer_peer import SeerSimulator

BIT_CONTINUE = 84  # coil of BitIn20
BIT_RETRY_BUTTON = 85  # coil of BitIn21


def wait_until(ready, timeout=8.0, message="条件未在时限内满足"):
    deadline = monotonic() + timeout
    while not ready():
        if monotonic() >= deadline:
            raise AssertionError(message)
        sleep(0.02)


@unittest.skipUnless(sdk_available(), "flexiv_amr SDK wheel is not installed")
class VisionWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("mddriver.modbus.sleep"))
        inputs = Inputs(pause=5, stop=1)
        self.robot = self.enterContext(
            FlexivSimulator(route_index=2, run_seconds=60, inputs=inputs, plans_without_route=(1, 2, 12))
        )
        self.vehicle = self.enterContext(SeerSimulator())
        self.hub = FakeCameraHub()
        config = RobotConfig(port=self.robot.port, route_index=2, inputs=inputs, exclusive_control_word=True)
        self.server = self.enterContext(
            WebServer(
                0,
                RobotController(config),
                allow_start=True,
                agv_controller=AgvController(AgvConfig(host="127.0.0.1", **self.vehicle.ports)),
                managed=True,
                camera_hub=self.hub,
            )
        )
        backend = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        backend.start()
        self.addCleanup(backend.join)
        self.addCleanup(self.server.shutdown)

        app = create_fastapi_app(self.server, self.server.server_port)
        front = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
        front_thread = Thread(target=front.run, daemon=True)
        front_thread.start()
        wait_until(lambda: front.started, message="FastAPI 未启动")
        self.port = front.servers[0].sockets[0].getsockname()[1]

        def stop_front():
            front.should_exit = True
            front_thread.join(timeout=10)

        self.addCleanup(stop_front)

        revisions = {path: self.api("GET", f"{path}/config")[1]["connection_id"] for path in ("/api", "/api/agv")}
        for path in ("/api", "/api/agv"):
            code, body = self.api("POST", f"{path}/connection", {"host": "127.0.0.1", "connection_id": revisions[path]})
            self.assertEqual(code, 200, body)

    # ---- helpers
    def request(self, method, path, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(
                method,
                path,
                json.dumps(body) if body is not None else None,
                {**({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})},
            )
            response = connection.getresponse()
            return response.status, response, response.read()
        finally:
            connection.close()

    def api(self, method, path, body=None):
        code, _, data = self.request(method, path, body)
        return code, (json.loads(data) if data else None)

    def submit(self, **fields):
        code, body = self.api("POST", "/api/v1/vision-tasks", {"confirmed": True, **fields})
        self.assertEqual(code, 202, body)
        return body["task_id"]

    def view(self, task_id):
        code, body = self.api("GET", f"/api/v1/vision-tasks/{task_id}")
        self.assertEqual(code, 200, body)
        return body

    def wait_stage(self, task_id, stage, timeout=10.0):
        deadline = monotonic() + timeout
        while True:
            code, body = self.api("GET", f"/api/v1/vision-tasks/{task_id}?wait_state={stage}&timeout=1")
            self.assertEqual(code, 200, body)
            if body["stage"] == stage:
                return body
            if body["finished"] or monotonic() >= deadline:
                self.fail(f"视觉任务未进入 {stage}：{body}")

    def wait_finished(self, task_id, timeout=10.0):
        wait_until(lambda: self.view(task_id)["finished"], timeout, "视觉任务未结束")
        return self.view(task_id)

    def decide(self, task_id, capture_seq, action, **extra):
        return self.api(
            "POST", f"/api/v1/vision-tasks/{task_id}/decision", {"capture_seq": capture_seq, "action": action, **extra}
        )

    def ack(self, task_id, capture_seq, received, **extra):
        return self.api(
            "POST", f"/api/v1/vision-tasks/{task_id}/ack", {"capture_seq": capture_seq, "received": received, **extra}
        )

    def plan_starts(self):
        return [words[0] for address, words in self.model.writes if address == 20]

    @property
    def model(self):
        return self.robot.model

    def wait_plan(self, plan_id):
        wait_until(lambda: self.model.plan_id == plan_id and self.model.running, message=f"程序 {plan_id} 未运行")

    def end_plan(self):
        with self.model._lock:
            self.model._running_until = monotonic() - 1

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

    def coil(self, address):
        return [values[0] for function, written, values in self.model.write_log if function == 0x05 and written == address]

    def wait_pulse(self, address, expected):
        wait_until(lambda: self.coil(address)[: len(expected)] == expected, message=f"线圈 {address} 写入序列不符：{self.coil(address)}")

    def queue_view(self):
        return self.api("GET", "/api/tasks")[1]

    # ---- plan 12
    def test_plan12_power_photo_retry_repeats_calibration_and_power(self):
        task = self.submit(program_id=12, int3=1, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(12)
        self.assertEqual(self.model.holding_writes[26], (1, 0))  # IntIn3 = 1
        self.assertTrue(self.model.control_word & (1 << 12))  # first start calibrates
        self.assertEqual(self.view(task)["stage"], "waiting_capture_trigger")

        self.model.vision_bits = {22}
        view = self.wait_stage(task, "awaiting_receipt")
        capture = view["current_capture"]
        self.assertEqual((capture["camera"], capture["trigger_bit"], capture["capture_seq"]), ("Head", 22, 1))
        self.assertEqual(self.coil(BIT_CONTINUE), [0])  # held at the pose until the photo is acknowledged and judged
        self.assertEqual(self.coil(BIT_RETRY_BUTTON), [0])
        self.assertEqual(view["allowed_actions"], ["pass", "retry_power", "retry_capture", "fail", "abort"])
        self.assertEqual(self.ack(task, 1, True)[1]["stage"], "awaiting_decision")

        code, _, data = self.request("GET", capture["zip_url"])
        self.assertEqual(code, 200)
        archive = zipfile.ZipFile(io.BytesIO(data))
        manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual((manifest["camera"], manifest["metadata"]["task_id"]), ("Head", task))
        self.assertEqual(len(archive.namelist()), 1 + manifest["frame_count"])
        self.assertEqual(self.api("GET", capture["manifest_url"])[1]["serial"], "CPC2963000LL")
        self.assertEqual(self.request("GET", capture["photo_url"])[0], 200)

        self.assertEqual(self.decide(task, 2, "pass")[0], 409)  # wrong capture_seq
        self.assertEqual(self.decide(task, 1, "retry_button")[0], 400)  # plan 11 action
        self.assertEqual(self.decide(task, 1, "stage_error")[0], 400)  # stage check only
        code, body = self.decide(task, 1, "retry_action", reason="reader still dark")
        self.assertEqual((code, body["decision"]["action"]), (200, "retry_power"))
        self.wait_pulse(BIT_CONTINUE, [0, 1, 0])  # plan 12 ends normally, then the power is redone
        self.model.vision_bits = set()
        self.end_plan()

        self.wait_plan(2)  # plan 2 again, with a fresh force-control calibration
        self.assertEqual(self.model.holding_writes[24], (1, 0))
        self.assertTrue(self.model.control_word & (1 << 12))
        self.assertEqual(self.view(task)["stage"], "retrying")
        self.end_plan()

        self.wait_plan(12)
        self.assertFalse(self.model.control_word & (1 << 12))  # calibrated once already
        self.model.vision_bits = {22}
        view = self.wait_stage(task, "awaiting_receipt")
        self.assertEqual((view["capture_seq"], view["attempt"]), (2, 2))
        self.assertEqual(self.coil(BIT_CONTINUE).count(1), 1)
        self.assertEqual(self.decide(task, 2, "pass")[0], 200)  # one step is enough: the verdict implies receipt
        wait_until(lambda: self.coil(BIT_CONTINUE).count(1) == 2)
        self.model.vision_bits = set()
        self.end_plan()

        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "completed", final)
        self.assertEqual((final["task"]["state"], final["verdict"]), ("completed", "pass"))
        self.assertEqual(len(final["captures"]), 2)
        self.assertEqual(self.hub.watch_calls, [0.5])
        wait_until(lambda: self.hub.watching == 0)
        self.assertEqual(self.coil(BIT_CONTINUE).count(1), 2)  # one pulse per ended plan 12
        self.assertEqual(self.coil(BIT_CONTINUE)[-1], 0)
        self.assertEqual(self.coil(BIT_RETRY_BUTTON), [0, 0])  # only the start and end resets

    def test_plan12_stage_error_ends_the_plan_and_leaves_the_queue_open(self):
        task = self.submit(program_id=12, int3=2, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(12)
        self.assertEqual(self.model.holding_writes[26], (2, 0))
        self.model.vision_bits = {21}
        view = self.wait_stage(task, "awaiting_receipt")
        self.assertEqual(view["current_capture"]["camera"], "left")
        self.assertEqual(view["allowed_actions"], ["pass", "stage_error", "retry_capture", "fail", "abort"])
        self.assertEqual(self.decide(task, 1, "retry_power")[0], 400)  # no power retry for the stage check
        self.assertEqual(self.decide(task, 1, "handover", reason="plate not seated")[0], 200)
        self.wait_pulse(BIT_CONTINUE, [0, 1, 0])  # the plan ends normally
        self.model.vision_bits = set()
        self.end_plan()

        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "completed", final)
        self.assertEqual(final["verdict"], "stage_error")
        self.assertIn("plate not seated", final["message"])
        self.assertFalse(self.queue_view()["paused"])  # the model can arrange the next tasks right away
        self.assertEqual(self.plan_starts().count(12), 1)

        self.model.run_seconds = 0.3
        code, body = self.api("POST", "/api/tasks", {"kind": "program", "confirmed": True, "program_id": 12, "int3": 2})
        self.assertEqual(code, 202, body)
        wait_until(lambda: len(self.queue_view()["history"]) == 2, message="后续任务未完成")
        self.assertEqual(self.queue_view()["history"][-1]["state"], "completed")

    def run_plan12_to_pass(self, **fields):
        task = self.submit(program_id=12, int3=2, pulse_seconds=0.05, duration_sec=0.2, **fields)
        return self.finish_plan12(task)

    def finish_plan12(self, task):
        before = self.coil(BIT_CONTINUE).count(1)
        self.wait_plan(12)
        calibrated = bool(self.model.control_word & (1 << 12))
        self.model.vision_bits = {22}
        self.wait_stage(task, "awaiting_receipt")
        self.assertEqual(self.decide(task, 1, "pass")[0], 200)
        wait_until(lambda: self.coil(BIT_CONTINUE).count(1) == before + 1)
        self.model.vision_bits = set()
        self.end_plan()
        self.assertEqual(self.wait_finished(task)["stage"], "completed")
        return calibrated

    def test_plan12_is_bound_to_lm1_and_force_calibration_is_opt_in(self):
        programs = self.api("GET", "/api/programs")[1]["programs"]
        self.assertEqual(next(p for p in programs if p["program_id"] == 12)["station"], "LM1")

        self.assertEqual(self.vehicle.model.current_station, "LM1")
        self.assertTrue(self.run_plan12_to_pass())  # the first run on this session calibrates
        self.assertFalse(self.run_plan12_to_pass())  # already calibrated at LM1
        self.assertTrue(self.run_plan12_to_pass(force_calibration=True))  # explicit request
        self.assertFalse(self.run_plan12_to_pass(force_calibration=False))

        # Moving the AGV always means one calibration, even with force_calibration=False.
        self.arrive("LM4")
        task = self.submit(
            program_id=12, int3=2, pulse_seconds=0.05, duration_sec=0.2, force_calibration=False
        )
        self.wait_plan(1)  # IDLE before the AGV moves
        self.end_plan()
        wait_until(lambda: any(code == 3051 for code, _ in self.vehicle.model.commands), message="AGV 未下发导航")
        self.assertEqual(self.vehicle.model.target_id, "LM1")
        self.arrive("LM1")
        self.assertTrue(self.finish_plan12(task))
        self.assertFalse(self.run_plan12_to_pass())  # only once per move
        self.assertTrue(self.run_plan12_to_pass(force_calibration=True))
        self.assertFalse(self.run_plan12_to_pass())

        bad = {"kind": "vision", "confirmed": True, "program_id": 12, "force_calibration": "yes"}
        self.assertEqual(self.api("POST", "/api/tasks", bad)[0], 400)
        body = {"confirmed": True, "program_id": 12, "force_calibration": "yes"}
        self.assertEqual(self.api("POST", "/api/v1/vision-tasks", body)[0], 422)
        plain = {"kind": "program", "confirmed": True, "program_id": 12, "int3": 2, "force_calibration": 1}
        self.assertEqual(self.api("POST", "/api/tasks", plain)[0], 400)

    def test_plan12_fail_holds_the_robot_and_pauses_the_queue(self):
        task = self.submit(program_id=12, int3=2, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(12)
        self.model.vision_bits = {21}
        self.wait_stage(task, "awaiting_receipt")
        self.assertEqual(self.decide(task, 1, "fail", reason="camera blocked")[0], 200)
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "failed", final)
        self.assertIn("camera blocked", final["message"])
        self.assertTrue(self.queue_view()["paused"])
        self.assertEqual(self.coil(BIT_CONTINUE), [0, 0])  # never released the robot

    def test_lost_photo_is_shot_again_at_the_same_pose_with_the_original_press_time(self):
        task = self.submit(program_id=12, int3=2, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(12)
        self.assertEqual(self.ack(task, 1, True)[0], 409)  # nothing to acknowledge yet
        self.model.vision_bits = {30}
        sleep(0.2)
        self.model.vision_bits = {30, 23}
        first = self.wait_stage(task, "awaiting_receipt")["current_capture"]
        self.assertIsNotNone(first["button_pressed_ts_ms"])
        self.assertEqual(self.ack(task, 2, False)[0], 409)  # wrong capture_seq
        self.assertEqual(self.ack(task, 1, False)[1]["action"], "retry_capture")

        wait_until(lambda: self.view(task)["capture_seq"] == 2, message="未原地重拍")
        view = self.wait_stage(task, "awaiting_receipt")
        second = view["current_capture"]
        self.assertEqual(second["button_pressed_ts_ms"], first["button_pressed_ts_ms"])  # the press time is kept
        self.assertGreaterEqual(second["capture_ts_ms"], first["capture_ts_ms"])
        self.assertEqual(view["captures"][0]["received"], False)
        self.assertEqual(len(self.hub.bursts), 2)
        self.assertEqual(self.plan_starts().count(12), 1)  # same plan run, same pose
        self.assertEqual(self.coil(BIT_CONTINUE), [0])

        self.assertEqual(self.ack(task, 2, True)[1]["stage"], "awaiting_decision")
        self.assertEqual(self.decide(task, 2, "pass")[0], 200)
        self.wait_pulse(BIT_CONTINUE, [0, 1, 0])
        self.model.vision_bits = set()
        self.end_plan()
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "completed", final)
        self.assertEqual([c["received"] for c in final["captures"]], [False, True])

    def test_reshoots_are_limited(self):
        task = self.submit(program_id=12, int3=2, pulse_seconds=0.05, duration_sec=0.2, max_reshoots=1)
        self.wait_plan(12)
        self.model.vision_bits = {23}
        self.wait_stage(task, "awaiting_receipt")
        self.assertEqual(self.ack(task, 1, False)[0], 200)
        wait_until(lambda: self.view(task)["capture_seq"] == 2)
        self.wait_stage(task, "awaiting_receipt")
        self.assertEqual(self.ack(task, 2, False)[0], 200)
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "failed", final)
        self.assertIn("重拍已达 1 次", final["message"])
        self.assertEqual(self.coil(BIT_CONTINUE), [0, 0])

    def test_plan12_without_arrival_signal_fails_when_the_plan_ends(self):
        self.model.run_seconds = 0.4
        task = self.submit(program_id=12, int3=1)
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "failed", final)
        self.assertIn("没有收到拍照到位信号", final["message"])
        self.assertEqual(self.hub.bursts, [])

    def test_camera_failure_fails_and_releases_the_signals(self):
        self.hub.fail_burst = "USB 掉线"
        task = self.submit(program_id=12, int3=1, pulse_seconds=0.05)
        self.wait_plan(12)
        self.model.vision_bits = {22}
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "failed", final)
        self.assertIn("USB 掉线", final["message"])
        self.assertEqual(self.coil(BIT_CONTINUE), [0, 0])  # never released the robot
        self.assertEqual(self.hub.watching, 0)

    # ---- plan 11
    def test_plan11_holds_until_pass_and_retries_the_button(self):
        task = self.submit(program_id=11, int2=1, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(11)
        self.assertEqual(self.model.holding_writes[24], (1, 0))
        self.model.vision_bits = {23}
        view = self.wait_stage(task, "awaiting_receipt")
        self.assertEqual((view["current_capture"]["camera"], view["allowed_actions"][1]), ("right", "retry_button"))
        sleep(0.3)
        self.assertEqual(self.coil(BIT_CONTINUE), [0])  # the robot is held at the capture pose
        self.assertEqual(self.coil(BIT_RETRY_BUTTON), [0])
        self.assertEqual(self.decide(task, 1, "retry_power")[0], 400)

        self.assertEqual(self.decide(task, 1, "retry_button")[0], 200)
        self.wait_pulse(BIT_RETRY_BUTTON, [0, 1, 0])
        self.assertEqual(self.coil(BIT_CONTINUE), [0])
        self.model.vision_bits = set()  # the robot presses again and later raises the signal again
        sleep(0.3)
        self.assertEqual(self.view(task)["capture_seq"], 1)  # no new photo while the signal is low
        self.model.vision_bits = {23}
        view = self.wait_stage(task, "awaiting_receipt")
        self.assertEqual((view["capture_seq"], view["attempt"]), (2, 2))

        self.assertEqual(self.decide(task, 2, "pass")[0], 200)
        self.wait_pulse(BIT_CONTINUE, [0, 1, 0])
        self.model.vision_bits = set()
        self.end_plan()
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "completed", final)
        self.assertEqual(final["task"]["state"], "completed")
        self.assertEqual(self.coil(BIT_RETRY_BUTTON).count(1), 1)
        self.assertEqual(self.coil(BIT_CONTINUE).count(1), 1)

    def test_plan11_records_the_button_press_time_and_presses_again_on_request(self):
        task = self.submit(program_id=11, int2=1, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(11)
        before = int(time() * 1000)
        self.model.vision_bits = {30}  # BitOut30: the robot pressed the button
        sleep(0.4)
        self.model.vision_bits = {30, 23}  # then it is in position
        view = self.wait_stage(task, "awaiting_receipt")
        first = view["current_capture"]
        self.assertGreaterEqual(first["button_pressed_ts_ms"], before)
        self.assertGreaterEqual(first["trigger_ts_ms"] - first["button_pressed_ts_ms"], 300)
        self.assertEqual(first["press_to_trigger_ms"], first["trigger_ts_ms"] - first["button_pressed_ts_ms"])
        self.assertEqual(first["press_to_capture_ms"], first["capture_ts_ms"] - first["button_pressed_ts_ms"])
        manifest = self.api("GET", first["manifest_url"])[1]
        self.assertEqual(manifest["button_pressed_ts_ms"], first["button_pressed_ts_ms"])
        self.assertEqual(manifest["capture_ts_ms"], first["capture_ts_ms"])
        headers = self.request("GET", first["photo_url"])[1]
        self.assertEqual(headers.getheader("X-Button-Pressed-Ts-Ms"), str(first["button_pressed_ts_ms"]))
        self.assertEqual(headers.getheader("X-Capture-Ts-Ms"), str(first["capture_ts_ms"]))

        # Button not pressed: the plan is not ended, BitIn21 asks for another press.
        self.assertEqual(self.ack(task, 1, True)[0], 200)
        self.assertEqual(self.decide(task, 1, "retry_action")[1]["decision"]["action"], "retry_button")
        self.wait_pulse(BIT_RETRY_BUTTON, [0, 1, 0])
        self.assertEqual(self.coil(BIT_CONTINUE), [0])
        self.model.vision_bits = {30}  # in-position bits drop, BitOut30 is still high from the first press
        sleep(0.3)
        self.assertEqual(self.view(task)["capture_seq"], 1)
        self.model.vision_bits = set()
        sleep(0.2)
        rise = int(time() * 1000)
        self.model.vision_bits = {30}  # second press
        sleep(0.3)
        self.model.vision_bits = {30, 23}
        view = self.wait_stage(task, "awaiting_receipt")
        second = view["current_capture"]
        self.assertEqual((view["capture_seq"], view["attempt"]), (2, 2))
        self.assertGreaterEqual(second["button_pressed_ts_ms"], rise)
        self.assertGreater(second["button_pressed_ts_ms"], first["button_pressed_ts_ms"] + 500)

        # Button pressed: end normally with BitIn20.
        self.assertEqual(self.decide(task, 2, "pass")[0], 200)
        self.wait_pulse(BIT_CONTINUE, [0, 1, 0])
        self.model.vision_bits = set()
        self.end_plan()
        final = self.wait_finished(task)
        self.assertEqual((final["stage"], final["verdict"]), ("completed", "pass"), final)
        self.assertEqual(self.coil(BIT_RETRY_BUTTON).count(1), 1)

    def test_plan11_stale_button_signal_is_not_taken_for_a_new_press(self):
        task = self.submit(program_id=11, int2=1, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(11)
        self.model.vision_bits = {30, 23}
        first = self.wait_stage(task, "awaiting_receipt")["current_capture"]
        self.assertEqual(self.decide(task, 1, "retry_button")[0], 200)
        self.wait_pulse(BIT_RETRY_BUTTON, [0, 1, 0])
        self.model.vision_bits = {30}  # in-position drops, BitOut30 stays high
        sleep(0.3)
        self.model.vision_bits = {30, 23}  # in position again but no new press edge was seen
        view = self.wait_stage(task, "awaiting_receipt")
        self.assertEqual(view["capture_seq"], 2)
        self.assertIsNotNone(first["button_pressed_ts_ms"])
        self.assertIsNone(view["current_capture"]["button_pressed_ts_ms"])  # unknown, never guessed
        self.assertIsNone(view["current_capture"]["press_to_capture_ms"])

    def test_plan11_decision_timeout_keeps_the_robot_held(self):
        task = self.submit(program_id=11, int2=1, pulse_seconds=0.05, duration_sec=0.2, decision_timeout_sec=1)
        self.wait_plan(11)
        self.model.vision_bits = {22}
        final = self.wait_finished(task, 10)
        self.assertEqual(final["stage"], "failed", final)
        self.assertIn("保持在拍照位", final["message"])
        self.assertEqual(self.coil(BIT_CONTINUE), [0, 0])
        self.assertTrue(self.queue_view()["paused"])

    def test_stop_during_the_wait_for_a_decision_cancels_the_task(self):
        task = self.submit(program_id=11, int2=2, pulse_seconds=0.05, duration_sec=0.2)
        self.wait_plan(11)
        self.model.vision_bits = {21}
        self.wait_stage(task, "awaiting_receipt")
        revision = self.api("GET", "/api/config")[1]["connection_id"]
        code, body = self.api(
            "POST", "/api/robot/control", {"action": "stop", "connection_id": revision, "confirmed": True}
        )
        self.assertEqual(code, 200, body)
        final = self.wait_finished(task)
        self.assertEqual(final["stage"], "cancelled", final)
        self.assertEqual(self.hub.watching, 0)
        self.assertEqual(self.coil(BIT_CONTINUE), [0, 0])

    # ---- queue integration
    def test_vision_task_validation_and_plain_program_with_int3(self):
        bad = (
            {"program_id": 3, "int2": 1},
            {"program_id": 12, "int2": 1},
            {"program_id": 12, "int3": 3},
            {"program_id": 11},
            {"program_id": 11, "int2": 18},
            {"program_id": 12, "max_attempts": 0},
        )
        for fields in bad:
            code, body = self.api("POST", "/api/tasks", {"kind": "vision", "confirmed": True, **fields})
            self.assertEqual(code, 400, (fields, body))
        self.assertEqual(self.api("POST", "/api/v1/vision-tasks", {"confirmed": True, "program_id": 3})[0], 422)
        self.assertEqual(self.api("POST", "/api/v1/vision-tasks", {"confirmed": True, "program_id": 12, "x": 1})[0], 422)
        self.assertEqual(self.api("GET", "/api/v1/vision-tasks/" + "0" * 32)[0], 404)
        self.assertEqual(self.decide("0" * 32, 1, "pass")[0], 404)
        self.assertEqual(self.model.write_log, [])

        self.model.run_seconds = 0.3
        code, body = self.api("POST", "/api/tasks", {"kind": "program", "confirmed": True, "program_id": 12, "int3": 2})
        self.assertEqual(code, 202, body)
        wait_until(lambda: self.queue_view()["history"], message="程序 12 未完成")
        self.assertEqual(self.queue_view()["history"][0]["state"], "completed")
        self.assertEqual(self.model.holding_writes[26], (2, 0))

    def test_vision_task_needs_the_camera_service(self):
        self.server.camera_hub = None
        code, body = self.api("POST", "/api/tasks", {"kind": "vision", "confirmed": True, "program_id": 12, "int3": 1})
        self.assertEqual(code, 409, body)
        self.assertIn("相机", body["message"])

    def test_cancelled_pending_vision_task_is_reported_as_cancelled(self):
        self.api("POST", "/api/tasks/pause", {})
        task = self.submit(program_id=12, int3=1)
        self.assertEqual(self.view(task)["stage"], "queued")
        self.assertEqual(self.api("POST", "/api/tasks/cancel", {"task_id": task})[0], 200)
        self.assertEqual(self.view(task)["stage"], "cancelled")

    # ---- model API and preview switch
    def test_model_api_cameras_photo_stream_and_burst(self):
        self.assertEqual(self.request("GET", "/docs")[0], 200)
        paths = self.api("GET", "/openapi.json")[1]["paths"]
        self.assertIn("/api/v1/vision-tasks/{task_id}/decision", paths)
        self.assertEqual([c["name"] for c in self.api("GET", "/api/v1/cameras")[1]["cameras"]], ["Head", "left", "right"])

        code, response, data = self.request("GET", "/api/v1/cameras/Head/photo", headers={"Origin": "http://model.example"})
        self.assertEqual((code, response.getheader("Content-Type"), data[:3]), (200, "image/jpeg", b"\xff\xd8\xff"))
        self.assertGreater(int(response.getheader("X-Timestamp-Ms")), 1_700_000_000_000)
        self.assertEqual(response.getheader("Access-Control-Allow-Origin"), "*")
        self.assertEqual(self.request("GET", "/api/v1/cameras/CPC2963000LL/photo")[0], 200)
        self.assertEqual(self.request("GET", "/api/v1/cameras/nobody/photo")[0], 404)
        self.assertEqual(self.api("POST", "/api/v1/cameras/left/mode", {"width": 1, "height": 1, "fps": 1})[0], 400)
        self.assertEqual(self.api("POST", "/api/v1/cameras/left/mode", {"width": 640, "height": 480, "fps": 30})[0], 200)

        code, response, data = self.request("POST", "/api/v1/cameras/right/burst", {"duration_sec": 0.2})
        self.assertEqual((code, response.getheader("Content-Type")), (200, "application/zip"))
        self.assertEqual(response.getheader("X-Frame-Count"), "3")
        self.assertIn("manifest.json", zipfile.ZipFile(io.BytesIO(data)).namelist())
        self.assertEqual(self.request("GET", f"/api/v1/captures/{response.getheader('X-Capture-Id')}")[0], 200)

        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/api/v1/cameras/left/stream")
        stream = connection.getresponse()
        self.assertEqual(stream.getheader("Content-Type"), "multipart/x-mixed-replace; boundary=frame")
        chunk = stream.read(200)
        self.assertIn(b"X-Timestamp-Ms:", chunk)
        connection.close()
        wait_until(lambda: self.hub.open_streams == 0, 5, "断开后相机流未释放")

    def test_preview_switch_closes_human_streams_but_not_the_model_api(self):
        self.assertEqual(self.api("GET", "/api/preview/state")[1]["enabled"], False)
        self.assertEqual(self.request("GET", "/preview/stream/Head/rgb")[0], 503)
        self.assertEqual(self.request("GET", "/preview/snapshot/Head/rgb")[0], 503)
        self.assertEqual(self.request("GET", "/preview")[0], 200)  # the page itself is always reachable
        self.assertEqual(self.request("GET", "/api/v1/cameras/Head/photo")[0], 200)

        code, state = self.api("POST", "/api/preview/state", {"enabled": True})
        self.assertEqual((code, state["enabled"], state["cameras_online"]), (200, True, 3))
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", "/preview/stream/Head/rgb")
        stream = connection.getresponse()
        self.assertEqual(stream.status, 200)
        self.assertIn(b"--frame", stream.read(100))
        self.assertEqual(self.api("GET", "/api/preview/state")[1]["viewers"], 1)

        self.api("POST", "/api/preview/state", {"enabled": False})
        deadline = monotonic() + 5
        while stream.read(4096) and monotonic() < deadline:
            pass  # the stream must end on its own
        self.assertLess(monotonic(), deadline, "关闭预览后画面流没有结束")
        connection.close()
        wait_until(lambda: self.hub.open_streams == 0 and self.api("GET", "/api/preview/state")[1]["viewers"] == 0)
        self.assertEqual(self.request("GET", "/preview/stream/Head/rgb")[0], 503)
        self.assertEqual(self.request("GET", "/api/v1/cameras/Head/photo")[0], 200)
        stream_connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        stream_connection.request("GET", "/api/v1/cameras/Head/stream")
        self.assertEqual(stream_connection.getresponse().status, 200)
        stream_connection.close()
        wait_until(lambda: self.hub.open_streams == 0)

    def test_legacy_pages_and_api_are_served_through_the_same_port(self):
        code, response, page = self.request("GET", "/tasks")
        self.assertEqual(code, 200)
        self.assertIn("人工视频预览", page.decode())
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(self.api("GET", "/api/health")[1]["mode"], "managed")
        programs = self.api("GET", "/api/programs")[1]["programs"]
        self.assertEqual(programs[-1]["program_id"], 12)
        self.assertEqual(self.request("GET", "/preview.js")[0], 200)
        self.assertEqual(self.api("GET", "/api/nope")[0], 404)

        # The built-in HTTP server answers the preview switch too.
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request("POST", "/api/preview/state", json.dumps({"enabled": True}), {"Content-Type": "application/json"})
        reply = connection.getresponse()
        self.assertEqual((reply.status, json.loads(reply.read())["enabled"]), (200, True))
        connection.close()
        self.assertTrue(self.server.preview_gate.enabled)


if __name__ == "__main__":
    unittest.main()
