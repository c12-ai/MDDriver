"""FastAPI front end: route coverage, CORS isolation, server-sent events, async long poll and retry_power."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep, time
from unittest.mock import patch

from mddriver import agv as agv_module, cameras
from mddriver.agv import AgvConfig, AgvController, load_agv_config
from mddriver.cameras import CameraHub, Frame, encode_frame
from mddriver.config import Inputs, RobotConfig, load_robot_config
from mddriver.robot import RobotController
from mddriver.vision import CaptureStore
from mddriver.web import WebServer
from tests import fake_amr_sdk
from tests.fake_cameras import FakeCameraHub
from tests.modbus_peer import FlexivSimulator
from tests.seer_peer import SeerSimulator

BIT_CONTINUE = 84  # coil of BitIn20
EXPECTED_PATHS = {
    "/api/health", "/api/programs", "/api/plates", "/api/config", "/api/status", "/api/connection",
    "/api/programs/start", "/api/robot/control", "/api/agv/config", "/api/agv/status", "/api/agv/navigate",
    "/api/tasks", "/api/tasks/{task_id}", "/api/tasks/recover", "/api/preview/state",
    "/api/v1/events", "/api/v1/vision-tasks/{task_id}/events", "/api/v1/vision-tasks/{task_id}",
}  # fmt: skip


def wait_until(ready, timeout=8.0, message="条件未在时限内满足"):
    deadline = monotonic() + timeout
    while not ready():
        if monotonic() >= deadline:
            raise AssertionError(message)
        sleep(0.02)


class EventReader:
    """Reads one server-sent event stream on its own thread."""

    def __init__(self, port: int, path: str) -> None:
        self.events: list[tuple[str, dict]] = []
        self.closed = Event()
        self.status = 0
        self._connection = HTTPConnection("127.0.0.1", port, timeout=15)
        self._connection.request("GET", path)
        response = self._connection.getresponse()
        self.status = response.status
        self.content_type = response.getheader("Content-Type")
        self._thread = Thread(target=self._read, args=(response,), daemon=True)
        self._thread.start()

    def _read(self, response) -> None:
        name, data = "message", []
        try:
            while True:
                line = response.readline()
                if not line:
                    return
                text = line.decode().rstrip("\r\n")
                if text.startswith("event:"):
                    name = text[6:].strip()
                elif text.startswith("data:"):
                    data.append(text[5:].strip())
                elif text == "" and data:
                    self.events.append((name, json.loads("".join(data))))
                    name, data = "message", []
        except (OSError, ValueError):
            return
        finally:
            self.closed.set()

    def names(self) -> list[str]:
        return [name for name, _ in list(self.events)]

    def wait_for(self, name: str, predicate=lambda data: True, timeout: float = 8.0) -> dict:
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            for event, data in list(self.events):
                if event == name and predicate(data):
                    return data
            sleep(0.02)
        raise AssertionError(f"未收到事件 {name}：{self.names()}")

    def close(self) -> None:
        self._connection.close()


class FastApiServerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("mddriver.modbus.sleep"))
        self.enterContext(patch.object(agv_module, "_flexiv_amr", fake_amr_sdk))
        inputs = Inputs(pause=5, stop=1)
        self.robot = self.enterContext(
            FlexivSimulator(route_index=2, run_seconds=60, inputs=inputs, plans_without_route=(1, 2, 12))
        )
        self.vehicle = self.enterContext(SeerSimulator())
        self.hub = FakeCameraHub()
        config = RobotConfig(
            host="127.0.0.1", port=self.robot.port, route_index=2, inputs=inputs, exclusive_control_word=True
        )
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
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.port = self.server.server_port

        def stop():
            self.server.shutdown()
            thread.join(timeout=10)

        self.addCleanup(stop)
        self.readers: list[EventReader] = []
        self.addCleanup(lambda: [reader.close() for reader in self.readers])
        self.pool = self.enterContext(ThreadPoolExecutor())

        for path in ("/api", "/api/agv"):
            revision = self.api("GET", f"{path}/config")[1]["connection_id"]
            code, body = self.api("POST", f"{path}/connection", {"host": "127.0.0.1", "connection_id": revision})
            self.assertEqual(code, 200, body)

    # ---- helpers
    def request(self, method, path, body=None, headers=None, raw=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            payload = raw if raw is not None else (json.dumps(body) if body is not None else None)
            sent = {**({"Content-Type": "application/json"} if payload is not None else {}), **(headers or {})}
            connection.request(method, path, payload, sent)
            response = connection.getresponse()
            return response.status, response, response.read()
        finally:
            connection.close()

    def api(self, method, path, body=None, headers=None):
        code, _, data = self.request(method, path, body, headers)
        return code, (json.loads(data) if data else None)

    def stream(self, path):
        reader = EventReader(self.port, path)
        self.readers.append(reader)
        self.assertEqual((reader.status, reader.content_type), (200, "text/event-stream; charset=utf-8"))
        return reader

    @property
    def model(self):
        return self.robot.model

    def wait_plan(self, plan_id):
        wait_until(lambda: self.model.plan_id == plan_id and self.model.running, message=f"程序 {plan_id} 未运行")

    def end_plan(self):
        with self.model._lock:
            self.model._running_until = monotonic() - 1

    def coil(self, address):
        return [v[0] for function, written, v in self.model.write_log if function == 0x05 and written == address]

    # ---- routes and security
    def test_openapi_lists_every_migrated_route(self):
        spec = self.api("GET", "/openapi.json")[1]
        self.assertLessEqual(EXPECTED_PATHS, set(spec["paths"]))
        self.assertEqual(self.request("GET", "/docs")[0], 200)

        def names(path):
            return [p["name"] for p in spec["paths"][path]["get"].get("parameters", [])]

        self.assertEqual(names("/api/status"), ["poll", "include_plan_id", "connection_id"])
        self.assertEqual(names("/api/agv/status"), ["poll", "connection_id"])

        posts = [
            (path, item["post"]) for path, item in spec["paths"].items() if path.startswith("/api/") and "post" in item
        ]
        legacy = [(p, op) for p, op in posts if not p.startswith("/api/v1/")]
        self.assertEqual(len(legacy), 21)
        for path in ("/api/connection/save", "/api/agv/connection/save"):
            self.assertIn(path, dict(legacy))
        for path, operation in legacy:
            schema = operation["requestBody"]["content"]["application/json"]["schema"]
            self.assertEqual(schema["type"], "object", path)
            self.assertFalse(schema.get("additionalProperties", True), path)
            if path not in ("/api/tasks/pause", "/api/tasks/resume"):
                self.assertTrue(schema["properties"], path)
        start = dict(posts)["/api/programs/start"]["requestBody"]["content"]["application/json"]
        task = dict(posts)["/api/tasks"]["requestBody"]["content"]["application/json"]
        self.assertEqual(start["schema"]["properties"]["program_id"]["maximum"], 14)
        choices = task["schema"]["properties"]["program_id"]["anyOf"]
        self.assertEqual([item["maximum"] for item in choices if item["type"] == "integer"], [14])
        self.assertEqual(start["example"]["program_id"], 3)
        self.assertIn("202", dict(posts)["/api/tasks"]["responses"])

        for path in ("/api/config", "/api/programs", "/api/tasks", "/api/agv/status", "/api/health"):
            content = spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]
            self.assertIn("$ref", content["schema"], path)

    def test_verified_endpoints_persist_with_mapping_and_stale_save_rejected(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        for name, prefix in (("robot", "/api"), ("agv", "/api/agv")):
            path = folder / f"{name}.toml"
            if name == "robot":
                example = (Path(__file__).resolve().parents[1] / "robot.example.toml").read_text()
                path.write_text(example.replace("exclusive_control_word = false", "exclusive_control_word = true # original"))
            else:
                path.write_text('host = "127.0.0.2" # original\nstations = ["LM1", "LM4"]\n')
            original = path.read_bytes()
            save = prefix + "/connection/save"
            revision = self.api("GET", prefix + "/config")[1]["connection_id"]
            body = {"connection_id": revision}
            self.assertEqual(self.api("POST", save, body)[0], 409)
            setattr(self.server, name + "_path", path)
            self.assertTrue(self.api("GET", prefix + "/config")[1]["can_save_endpoint"])
            self.assertEqual(self.api("POST", save, {**body, "host": "127.0.0.3"})[0], 400)
            code, data = self.api("POST", prefix + "/connection", {**body, "host": "127.0.0.1", "reconnect": True})
            self.assertEqual(code, 200, data)
            self.assertEqual(self.api("POST", save, body)[0], 409)
            self.assertEqual(path.read_bytes(), original)
            body = {"connection_id": data["config"]["connection_id"]}
            self.assertEqual(self.api("POST", save, body)[0], 200)
            self.assertIn("# original", path.read_text())
            if name == "robot":
                saved = load_robot_config(path)
                self.assertEqual(saved.port, self.robot.port)
                self.assertFalse(saved.exclusive_control_word)
                self.assertEqual(saved.inputs.start, 0)
            else:
                saved = load_agv_config(path)
                self.assertEqual(saved.stations, ("LM1", "LM4"))
                for key, value in self.vehicle.ports.items():
                    self.assertEqual(getattr(saved, key), value)
            self.assertEqual(saved.host, "127.0.0.1")
            code, data = self.api("POST", prefix + "/disconnect", body)
            self.assertEqual(code, 200, data)
            self.assertEqual(self.api("POST", save, {"connection_id": data["config"]["connection_id"]})[0], 409)

    def test_direct_running_program_blocks_connection_changes_on_both_devices(self):
        revision = self.api("GET", "/api/config")[1]["connection_id"]
        code, data = self.api("POST", "/api/programs/start", {
            "confirmed": True, "connection_id": revision, "program_id": 4, "int2": 1,
        })
        self.assertEqual(code, 200, data)
        self.wait_plan(4)
        for prefix in ("/api", "/api/agv"):
            version = self.api("GET", prefix + "/config")[1]["connection_id"]
            for path in ("/disconnect", "/connection", "/settings", "/connection/save"):
                code, data = self.api("POST", prefix + path, {"connection_id": version})
                self.assertEqual(code, 409, data)
                self.assertIn("锁定", data["message"])
            self.assertTrue(self.api("GET", prefix + "/config")[1]["session_connected"])

    def test_navigation_locks_both_devices_and_bad_config_is_preserved(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "agv.toml"
        path.write_text("invalid = [")
        self.server.agv_path = path
        body = {"connection_id": self.api("GET", "/api/agv/config")[1]["connection_id"]}
        self.assertEqual(self.api("POST", "/api/agv/connection/save", body)[0], 409)
        self.assertEqual(path.read_text(), "invalid = [")
        with self.vehicle.model._lock:
            self.vehicle.model.task_status = 2
        for prefix in ("/api", "/api/agv"):
            revision = self.api("GET", prefix + "/config")[1]["connection_id"]
            code, data = self.api("POST", prefix + "/disconnect", {"connection_id": revision})
            self.assertEqual(code, 409, data)
            self.assertIn("导航", data["message"])

    def test_cors_is_limited_to_the_model_api_and_controls_stay_same_origin(self):
        foreign = {"Origin": "http://model.example"}
        code, response, _ = self.request("GET", "/api/v1/cameras/Head/photo", headers=foreign)
        self.assertEqual((code, response.getheader("Access-Control-Allow-Origin")), (200, "*"))
        code, response, _ = self.request(
            "OPTIONS", "/api/v1/vision-tasks", headers={**foreign, "Access-Control-Request-Method": "POST"}
        )
        self.assertEqual((code, response.getheader("Access-Control-Allow-Origin")), (204, "*"))

        for path in ("/api/tasks", "/api/programs/start", "/api/agv/navigate"):
            with self.subTest(path=path):
                code, response, _ = self.request("POST", path, {"confirmed": True}, headers=foreign)
                self.assertEqual(code, 403)
                self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        code, response, _ = self.request("GET", "/api/config", headers=foreign)
        self.assertEqual(code, 200)
        self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")

    def test_json_guards_on_the_flow_api(self):
        self.assertEqual(self.request("POST", "/api/tasks", headers={"Content-Type": "text/plain"}, raw="{}")[0], 415)
        self.assertEqual(self.request("POST", "/api/tasks", raw="")[0], 400)
        self.assertEqual(self.request("POST", "/api/tasks", raw="[1]")[0], 400)
        self.assertEqual(self.request("POST", "/api/tasks", raw=json.dumps({"pad": "x" * 9000}))[0], 400)
        self.assertEqual(self.request("POST", "/api/start", {})[0], 403)  # managed mode has no direct start
        self.assertEqual(self.api("GET", "/api/status?poll=1")[0], 400)
        self.assertEqual(self.api("GET", "/api/agv/status?poll=2&connection_id=1")[0], 400)
        self.assertEqual(self.api("GET", "/api/nope")[0], 404)
        self.assertEqual(self.api("POST", "/api/nope", {})[0], 404)
        for bad in (True, "1"):
            body = {"kind": "program", "confirmed": True, "program_id": 2, "int2": bad}
            self.assertEqual(self.api("POST", "/api/tasks", body)[0], 400)

    # ---- event stream
    def test_event_stream_sends_a_snapshot_then_live_changes(self):
        reader = self.stream("/api/v1/events")
        snapshot = reader.wait_for("snapshot")
        self.assertEqual(set(snapshot), {"robot", "agv", "queue", "task_report", "preview"})
        self.assertTrue(snapshot["robot"]["config"]["session_connected"])
        self.assertFalse(snapshot["preview"]["enabled"])
        self.assertFalse(snapshot["queue"]["paused"])

        self.assertEqual(self.api("POST", "/api/preview/state", {"enabled": True})[0], 200)
        reader.wait_for("preview", lambda data: data["enabled"] is True)
        self.assertEqual(self.api("POST", "/api/tasks/pause", {})[0], 200)
        reader.wait_for("queue", lambda data: data["paused"] is True)
        self.assertEqual(self.api("POST", "/api/tasks/resume", {})[0], 200)
        reader.wait_for("queue", lambda data: data["paused"] is False)

        revision = self.api("GET", "/api/config")[1]["connection_id"]
        self.assertEqual(self.api("POST", "/api/disconnect", {"connection_id": revision})[0], 200)
        reader.wait_for("robot", lambda data: data["config"]["session_connected"] is False)

        self.server.shutdown()  # an open stream must not keep the server from stopping
        self.assertTrue(reader.closed.wait(10))

    # ---- vision task events, async long poll and retry_power
    def test_vision_task_events_async_wait_and_retry_power_with_param(self):
        code, body = self.api(
            "POST", "/api/v1/vision-tasks",
            {"confirmed": True, "program_id": 12, "int3": 1, "pulse_seconds": 0.05, "duration_sec": 0.2},
        )  # fmt: skip
        self.assertEqual(code, 202, body)
        task = body["task_id"]
        events = self.stream(f"/api/v1/vision-tasks/{task}/events")
        self.assertEqual(self.api("GET", "/api/v1/vision-tasks/nope/events")[0], 404)
        events.wait_for("vision_task")
        self.wait_plan(12)

        waiting = self.pool.submit(
            self.api, "GET", f"/api/v1/vision-tasks/{task}?wait_state=awaiting_receipt&timeout=10"
        )
        sleep(0.2)
        self.assertFalse(waiting.done())  # parked on the event loop until the stage is reached
        self.model.vision_bits = {22}
        code, view = waiting.result(timeout=10)
        self.assertEqual((code, view["stage"], view["capture_seq"]), (200, "awaiting_receipt", 1))
        events.wait_for("vision_task", lambda data: data["stage"] == "awaiting_receipt")

        ack = self.api("POST", f"/api/v1/vision-tasks/{task}/ack", {"capture_seq": 1, "received": True})
        self.assertEqual(ack[1]["stage"], "awaiting_decision")
        events.wait_for("vision_task", lambda data: data["stage"] == "awaiting_decision")

        def decide(action, **extra):
            return self.api(
                "POST", f"/api/v1/vision-tasks/{task}/decision", {"capture_seq": 1, "action": action, **extra}
            )

        self.assertEqual(decide("retry_power", param=2)[0], 400)
        self.assertEqual(decide("retry_power", param=True)[0], 422)
        self.assertEqual(self.api("GET", f"/api/v1/vision-tasks/{task}")[1]["stage"], "awaiting_decision")
        self.assertEqual(decide("retry_power", param=0)[0], 200)  # redo the power as OFF, whatever power_int2 says
        wait_until(lambda: self.coil(BIT_CONTINUE).count(1) == 1)
        self.model.vision_bits = set()
        self.end_plan()

        self.wait_plan(2)
        self.assertEqual(self.model.holding_writes[24], (0, 0))  # IntIn2 = 0: power off
        self.assertTrue(self.model.control_word & (1 << 12))  # fresh force-control calibration
        events.wait_for("vision_task", lambda data: data["stage"] == "retrying")
        self.end_plan()

        self.wait_plan(12)
        self.model.vision_bits = {22}
        wait_until(lambda: self.api("GET", f"/api/v1/vision-tasks/{task}")[1]["capture_seq"] == 2)
        code, body = self.api("POST", f"/api/v1/vision-tasks/{task}/decision", {"capture_seq": 2, "action": "pass"})
        self.assertEqual(code, 200, body)
        wait_until(lambda: self.coil(BIT_CONTINUE).count(1) == 2)
        self.model.vision_bits = set()
        self.end_plan()

        final = events.wait_for("vision_task", lambda data: data["stage"] == "completed")
        self.assertEqual((final["verdict"], final["task"]["state"]), ("pass", "completed"))
        self.assertTrue(events.closed.wait(10))  # the stream ends with the task

    def test_webhook_and_sse_share_one_vision_run(self):
        from mddriver.webhooks import Webhooks
        from tests.test_webhooks import endpoint

        receiver, config, url = endpoint(self)
        hooks = Webhooks(config)
        self.server.webhooks = self.server.vision.webhooks = hooks
        spec = self.api("GET", "/openapi.json")[1]["paths"]
        for path in ("/api/tasks", "/api/v1/vision-tasks"):
            cb = next(iter(spec[path]["post"]["callbacks"].values()))
            self.assertIn("{$request.body#/callback_url}", cb)
        path = "/api/v1/vision-tasks"
        params = {
            "confirmed": True,
            "program_id": 12,
            "int3": 1,
            "request_id": "stable-run",
            "duration_sec": 0.2,
            "pulse_seconds": 0.05,
        }
        self.assertEqual(self.api("POST", path, {**params, "callback_url": url + "-wrong"})[0], 400)
        params["callback_url"] = url
        code, body = self.api("POST", path, params)
        self.assertEqual(code, 202, body)
        task = body["task_id"]
        self.assertEqual(self.api("POST", path, params)[1]["task_id"], task)
        self.assertEqual(self.api("POST", path, {**params, "callback_url": None})[0], 409)
        events = self.stream(body["status_url"] + "/events")
        self.wait_plan(12)
        self.model.vision_bits = {22}
        events.wait_for("vision_task", lambda data: data["stage"] == "awaiting_receipt")

        def received():
            return [json.loads(r[2]) for r in receiver.records]

        wait_until(lambda: len(received()) >= 3)
        ready = received()[2]
        self.assertEqual(ready["event"], "vision.capture_ready")
        self.assertEqual(ready["capture_seq"], 1)
        self.assertEqual(self.request("GET", ready["current_capture"]["photo_url"])[0], 200)
        ack = body["status_url"] + "/ack"
        for _ in range(2):
            self.assertEqual(self.api("POST", ack, {"received": True, "capture_seq": 1})[0], 200)
        wait_until(lambda: len(received()) >= 4)
        decide = body["status_url"] + "/decision"
        result = self.api("POST", decide, {"action": "pass", "capture_seq": 1})
        self.assertEqual(result[0], 200)
        self.assertEqual(self.api("POST", decide, {"action": "pass", "capture_seq": 1}), result)
        self.assertEqual(self.api("POST", decide, {"action": "fail", "capture_seq": 1})[0], 409)
        wait_until(lambda: self.coil(BIT_CONTINUE).count(1) == 1)
        self.model.vision_bits = set()
        self.end_plan()
        events.wait_for("vision_task", lambda d: d["finished"])
        wait_until(lambda: len(received()) >= 5)
        self.assertEqual(
            [e["event"] for e in received()],
            ["task.queued", "task.started", "vision.capture_ready", "vision.awaiting_decision", "task.completed"],
        )
        self.assertEqual([e["event_seq"] for e in received()], [1, 2, 3, 4, 5])
        self.assertEqual(received()[-1]["verdict"], "pass")
        report = self.api("GET", f"/api/tasks/{task}/deliveries")[1]["deliveries"]
        self.assertEqual(len(report), 5)
        self.assertNotIn(url, json.dumps(report))
        self.assertEqual(self.coil(BIT_CONTINUE).count(1), 1)
        self.api("POST", "/api/tasks/pause", {})
        data = {"kind": "home", "confirmed": True, "request_id": "retry", "callback_url": url}
        first = self.api("POST", "/api/tasks", data)[1]["task"]["id"]
        self.assertEqual(self.api("POST", "/api/tasks", data)[1]["task"]["id"], first)
        self.assertEqual(self.api("POST", "/api/tasks/cancel", {"task_id": first})[0], 200)
        wait_until(lambda: len(received()) >= 7)
        self.assertEqual(received()[-1]["event"], "task.cancelled")


class MemoryAndCameraTests(unittest.TestCase):
    def test_capture_store_is_bounded_by_bytes_but_keeps_the_newest(self):
        store = CaptureStore(limit=50, max_bytes=100)
        first = store.put(b"z" * 40, b"p" * 20, {})
        second = store.put(b"z" * 40, b"p" * 20, {})
        self.assertEqual(store.total_bytes, 60)  # 120 bytes > 100: the oldest goes
        self.assertIsNone(store.get(first))
        self.assertIsNotNone(store.get(second))
        big = store.put(b"z" * 450, b"p" * 50, {})
        self.assertIsNone(store.get(second))
        self.assertIsNotNone(store.get(big))  # a single oversized capture is still kept
        self.assertEqual(store.total_bytes, 500)

    def test_clean_frames_reuse_the_jpeg_encoded_for_the_ring(self):
        frame = Frame(1, int(time() * 1000), None, "RGB", 15.0, b"already-encoded")
        with patch.object(cameras, "_encode_jpeg", side_effect=AssertionError("must not re-encode")):
            self.assertEqual(encode_frame(frame, clean=True), b"already-encoded")

    def test_nested_watches_keep_the_longest_pre_roll(self):
        class Worker:
            def __init__(self):
                self.rings, self.clients = [], 0

            def set_ring(self, seconds):
                self.rings.append(seconds)

            def acquire_client(self):
                self.clients += 1

            def release_client(self):
                self.clients -= 1

        with patch.object(cameras, "discover_orbbec_cameras", return_value=[]):
            hub = CameraHub()
        worker = Worker()
        hub._workers[("SN1", "rgb")] = worker  # ty: ignore[invalid-assignment]
        hub.begin_watch(0.5)
        hub.begin_watch(2.0)
        hub.begin_watch(1.0)
        self.assertEqual(worker.rings, [0.5, 2.0])
        self.assertEqual(worker.clients, 1)
        hub.end_watch()
        hub.end_watch()
        self.assertEqual(worker.clients, 1)
        hub.end_watch()
        self.assertEqual((worker.rings[-1], worker.clients), (0, 0))


if __name__ == "__main__":
    unittest.main()
