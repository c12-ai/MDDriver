import json
import os
import secrets
import sqlite3
import struct
import tempfile
import tomllib
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread
from unittest.mock import patch

from mddriver.e350 import drive
from mddriver.e350.routes import ConnectionSettings
from mddriver.e350.service import E350Service
from mddriver.web import WebServer
from tests.test_e350_drive import Device
from tests.test_fastapi_sse import wait_until

PAYLOAD = struct.pack(">HHIHH", 0, 712, 400, 581, 0)


class SimulatedE350(StreamRequestHandler):
    def handle(self):
        while raw := self.rfile.read(12):
            tx, _, _, unit, fn, reg, count = struct.unpack(">HHHBBHH", raw)
            self.server.functions.append(fn)
            device = self.server.device
            if unit == 127:
                return  # simulate a disconnected unit
            if fn == 6:
                device.write(reg, count)
                if (reg, count) == (drive.DI, drive.FORWARD):
                    device.values[drive.DO] = 2
                    self.server.count += 1
                    self.server.result = struct.pack(">HHIHH", 0, device.values[drive.TORQUE], 400, 581, 0)
                self.wfile.write(raw)
                continue
            value = device.value(reg) % (1 << (16 * count))
            data = {drive.COUNT: struct.pack(">I", self.server.count), 0x20C8: self.server.result}.get(
                reg, value.to_bytes(2 * count, "big")
            )
            self.wfile.write(struct.pack(">HHHBBB", tx, 0, 3 + len(data), unit, fn, len(data)) + data)


class E350ApiTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.gateway = self.enterContext(ThreadingTCPServer(("127.0.0.1", 0), SimulatedE350))
        self.gateway.functions = []
        self.gateway.device = Device()
        self.gateway.result = PAYLOAD
        self.gateway.count = 20
        Thread(target=self.gateway.serve_forever, args=(0.03,), daemon=True).start()
        self.addCleanup(self.gateway.shutdown)
        self.key = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {"E350_TEST_ADMIN": self.key}))
        path = folder / "e350.toml"
        path.write_text(f'mode="tcp"\nport={self.gateway.server_address[1]}\nadmin_key_env="E350_TEST_ADMIN"\n')
        self.server = self.enterContext(WebServer(0, managed=True, e350_config=path))
        self.store = self.server.e350.store
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)
        wait_until(lambda: self.server._uvicorn.started)
        wait_until(lambda: bool(self.store.previous(f"tcp://127.0.0.1:{self.gateway.server_address[1]}", 1)))

    def call(self, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            conn.request(
                "POST" if body is not None else "GET",
                path,
                json.dumps(body) if body is not None else None,
                {"X-E350-Action": "1", "Content-Type": "application/json", **(headers or {})},
            )
            response = conn.getresponse()
            data = response.read()
            if "application/json" in response.getheader("Content-Type", ""):
                data = json.loads(data)
            return response.status, data
        finally:
            conn.close()

    def test_real_tcp_background_metrics_history_csv_and_ui(self):
        self.gateway.count += 2
        wait_until(lambda: self.store.query("")["total"] == 1)
        code, history = self.call("/e350/api/history")
        self.assertEqual((code, history["missed"], history["rows"][0]["torque"]), (200, 1, 0.712))
        csv = self.call("/e350/api/history.csv")[1]
        self.assertIn(b"0.712", csv)
        self.assertIn(b"tcp://127.0.0.1:", csv)
        self.assertEqual(self.call("/e350/api/metrics?unit=1")[1]["task"]["angle"], 40)
        self.assertEqual(self.call("/e350/api/metrics?unit=128")[0], 422)
        self.assertEqual(self.call("/e350/api/recording", [1, 2])[0], 200)
        self.assertEqual(self.call("/e350/api/recording", [0])[0], 400)
        self.assertEqual(self.call("/e350/api/manual", {"action": "tighten"})[0], 403)
        for action in ("start", "stop", "restart", "config"):
            self.assertEqual(self.call("/e350/api/" + action, {})[0], 404)
        for path in ("api/devices", "api/logs", "communication.js"):
            self.assertEqual(self.call("/e350/" + path)[0], 404)
        self.assertEqual(set(self.gateway.functions), {3})
        tasks = self.call("/tasks")[1]
        for marker in (b"e350-settings", b"e350-tighten", b"e350-loosen", b"e350-halt", b"/e350.js"):
            self.assertIn(marker, tasks)
        for path in ("/e350/", "/e350/manual/live"):
            self.assertEqual(self.call(path)[0], 307)
        for path in ("/e350/manual", "/e350/history", "/e350.js", "/openapi.json"):
            self.assertEqual(self.call(path)[0], 200, path)
        self.assertEqual(self.call("/e350/service.py")[0], 404)

    def test_delete_snapshot_requires_local_admin_and_preserves_progress(self):
        for unit in (2, 3):
            for i in range(4):
                self.store.commit("test", unit, i, 1000 * i, PAYLOAD)
        history = self.call("/e350/api/history?start=1000&end=3000&unit=2")[1]
        selection = {
            "start": 1000,
            "end": 3000,
            "unit": 2,
            "until": history["until"],
            "expected": 2,
            "confirm": "DELETE",
        }
        url = "/e350/api/history/delete"
        admin = {"Authorization": "Bearer " + self.key}
        self.assertEqual(self.call(url, selection)[0], 403)
        self.assertEqual(self.call(url, selection, {"Authorization": "Bearer invalid"})[0], 403)
        self.assertEqual(self.call(url, selection, {**admin, "Origin": "http://invalid"})[0], 403)
        self.assertEqual(self.call(url, {**selection, "confirm": "no"}, admin)[0], 422)
        self.assertEqual(self.call(url, {**selection, "expected": 1}, admin)[0], 400)
        self.assertEqual(self.store.query("")["total"], 6)
        self.store.commit("test", 2, 4, 1500, PAYLOAD)
        self.assertEqual(self.call(url, selection, admin), (200, {"ok": True, "deleted": 2}))
        self.assertEqual(self.call(url, selection, admin)[0], 400)
        self.assertEqual(self.store.query("")["total"], 5)
        self.assertEqual(self.store.previous("test", 2), 4)
        rows = self.store.query("")
        clear = {
            "start": 0,
            "end": 253402300799999,
            "unit": 0,
            "until": rows["until"],
            "expected": 5,
            "confirm": "DELETE",
        }
        self.assertEqual(self.call(url, clear, admin)[0], 200)
        self.store.commit("test", 2, 4, 1500, PAYLOAD)
        self.assertEqual(self.store.query("")["total"], 0)
        self.store.commit("test", 2, 5, 1501, PAYLOAD)
        self.assertGreater(self.store.query("")["until"], clear["until"])
        with closing(sqlite3.connect(self.store.path)) as db:
            self.assertEqual(db.execute("select sum(deleted) from deletion_audit").fetchone()[0], 7)
        self.server.e350.admin = None
        self.assertEqual(self.call(url, clear, admin)[0], 403)

    def test_manual_motion_requires_idle_queue_and_blocks_resume(self):
        from unittest.mock import Mock

        controller = Mock()
        controller.state.return_value = {"busy": True, "uncertain": False}
        with patch.object(self.server.e350, "controller", controller):
            self.assertEqual(self.call("/e350/api/manual", {"action": "tighten"})[0], 409)
            controller.submit.assert_not_called()
            self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
            self.assertEqual(self.call("/e350/api/manual", {"action": "tighten"})[0], 200)
            self.assertEqual(self.call("/api/tasks/resume", {})[0], 409)
            self.assertEqual(self.call("/e350/api/manual", {"action": "stop"})[0], 200)
            controller.state.return_value = {"busy": False, "uncertain": True}
            self.assertEqual(self.call("/api/tasks/resume", {})[0], 409)
            controller.state.return_value = {"busy": False, "uncertain": False}
            self.assertEqual(self.call("/api/tasks/resume", {})[0], 200)

    def test_first_setup_is_read_only_and_survives_restart(self):
        service = E350Service()
        service.path = self.store.path.parent / "first.toml"
        service.database = service.path.parent / "first.sqlite3"
        self.addCleanup(service.close)
        self.assertIsNone(service.worker)
        self.assertFalse(service.info()["configured"])
        params = {"revision": service.revision, "host": "127.0.0.1", "port": self.gateway.server_address[1]}
        with self.assertRaises(ValueError):
            service.update(ConnectionSettings(**params, unit=127), True)
        self.assertFalse(service.path.exists())
        service.update(ConnectionSettings(**params, unit=5), True)
        self.assertEqual(service.recorder.units, [5])
        self.assertIsNone(service.controller)
        service.close()
        service.path.write_text(service.path.read_text() + 'database="first.sqlite3"\n')
        loaded = E350Service(service.path)
        self.addCleanup(loaded.close)
        self.assertEqual(loaded.info()["config"], service.info()["config"])
        self.assertEqual(loaded.recorder.units, [5])
        self.assertEqual(set(self.gateway.functions), {3})

    def settings(self):
        info = self.call("/e350/api/status")[1]
        return dict(
            **info["config"],
            revision=info["revision"],
            control={
                "manual": True,
                "confirmed": True,
                "torque_min_nm": "0.100",
                "torque_max_nm": "1.000",
                "max_rpm": 500,
            },
        )

    def test_reconfigure_validation_and_authorization(self):
        params = self.settings()
        url = "/e350/api/connection"
        service = self.server.e350
        with patch.object(service, "operator", "192.0.2.1"):
            self.assertFalse(self.call("/e350/api/status")[1]["can_configure"])
            self.assertEqual(self.call(url, params)[0], 403)
        with self.assertRaises(PermissionError):
            service.update(ConnectionSettings(**params), False)
        self.assertEqual(self.call(url, {**params, "control": {**params["control"], "confirmed": False}})[0], 422)
        self.assertEqual(self.call(url, {**params, "control": {**params["control"], "max_rpm": 0}})[0], 400)
        self.assertEqual(self.call(url, {**params, "host": "0.0.0.0"})[0], 400)
        self.assertEqual(self.call(url, {**params, "unit": 127})[0], 400)
        self.assertFalse(service.controller)
        code, info = self.call(url, params)
        self.assertEqual(code, 200)
        self.assertTrue(info["live"])
        self.assertEqual(self.call(url, params)[0], 409)
        self.assertEqual(tomllib.loads(service.path.read_text())["admin_key_env"], "E350_TEST_ADMIN")
        params = self.settings()
        params["unit"] = 3
        self.assertEqual(self.call(url, params)[0], 400)
        del params["control"]
        service.controller.update(uncertain=True)
        self.assertEqual(self.call(url, params)[0], 409)
        service.controller.update(uncertain=False)
        code, info = self.call(url, params)
        self.assertEqual(code, 200)
        self.assertIsNone(info["control"])
        self.assertFalse(tomllib.loads(service.path.read_text())["manual"])
        self.assertEqual(service.recorder.units, [3])
        self.assertEqual(set(self.gateway.functions), {3})
        service.path.write_text(service.path.read_text() + "# changed outside MDDriver\n")
        self.assertEqual(self.call(url, self.settings())[0], 409)

    def test_tcp_inspect_tighten_record_and_stop(self):
        code, info = self.call("/e350/api/connection", self.settings())
        self.assertEqual(code, 200)
        self.assertFalse(info["idle"])
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)

        def state():
            return self.call("/e350/api/status")[1]["control"]

        url = "/e350/api/manual"

        def submit(action, **kwargs):
            code, result = self.call(url, dict(action=action, revision=state()["revision"], **kwargs))
            self.assertEqual(code, 200, result)
            return result

        submit("inspect")
        wait_until(lambda: state()["ready"])
        self.assertEqual(self.gateway.device.writes, [])
        result = submit("tighten", torque=650, speed=250)
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 409)
        submit("pulse")
        wait_until(lambda: not state()["busy"])
        self.assertEqual(state()["status"], "拧紧正常")
        self.assertEqual(
            self.gateway.device.writes,
            [(drive.TORQUE, 650), (drive.SPEED, 250), (drive.DI, drive.FORWARD), (drive.DI, drive.OFF)],
        )
        self.assertEqual(self.store.query("")["total"], 1)
        self.assertEqual(self.store.query("")["rows"][0]["torque"], 0.65)
        self.assertEqual(
            self.call(url, {"action": "tighten", "revision": result["revision"] - 1, "torque": 650, "speed": 250})[0],
            400,
        )
        submit("inspect")
        wait_until(lambda: state()["ready"])
        submit("loosen")
        submit("pulse")
        wait_until(lambda: (drive.DI, drive.REVERSE) in self.gateway.device.writes)
        self.assertEqual(self.call(url, {"action": "stop"})[0], 200)
        wait_until(lambda: not state()["busy"])
        self.assertEqual(state()["status"], "已停止")
        self.assertEqual(self.gateway.device.writes[-1], (drive.DI, drive.OFF))
        self.assertEqual(self.store.query("")["total"], 1)
