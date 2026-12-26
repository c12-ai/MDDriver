import json
import os
import secrets
import sqlite3
import struct
import tempfile
import time
import tomllib
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import Thread
from typing import cast
from unittest.mock import patch

from mddriver.config import RobotConfig
from mddriver.e350 import drive, events
from mddriver.e350.routes import ConnectionSettings
from mddriver.e350.service import E350Service
from mddriver.robot import RobotController
from mddriver.web import Connection, WebServer
from tests import required
from tests.modbus_peer import FlexivSimulator
from tests.test_e350_drive import Device
from tests.test_fastapi_sse import wait_until

PAYLOAD = struct.pack(">HHIHH", 0, 712, 400, 581, 0)


class Gateway(ThreadingTCPServer):
    functions: list[int]
    device: Device
    count: int
    result: bytes
    stuck: bool
    no_rotation: bool
    running: bool
    increment: int
    task: int
    result_code: int


class SimulatedE350(StreamRequestHandler):

    def handle(self):
        server = cast(Gateway, self.server)
        while raw := self.rfile.read(12):
            tx, _, _, unit, fn, reg, count = struct.unpack(">HHHBBHH", raw)
            server.functions.append(fn)
            device = server.device
            if unit == 127:
                return  # simulate a disconnected unit
            if fn == 16:
                if count != 2 or self.rfile.read(1) != b"\x04":
                    return
                device.write(reg, int.from_bytes(self.rfile.read(4), "big"))
                self.wfile.write(struct.pack(">HHHBBHH", tx, 0, 6, unit, fn, reg, count))
                continue
            if fn == 6:
                device.write(reg, count)
                if reg == drive.DI and not count & 15:
                    device.values[drive.DO] = int(getattr(server, "stuck", False))
                    device.values[drive.RPM] = 0
                if reg == drive.DI and count & 15 == 8 and not getattr(server, "no_rotation", False):
                    device.values[drive.RPM] = device.values.get(0xE138 + ((count >> 4) & 15) * 100, 0)
                if reg == drive.DI and count & 15 == 1:
                    task = (count >> 4) & 15
                    device.values[drive.DO] = 1 if getattr(server, "running", False) else 2
                    server.count = (server.count + getattr(server, "increment", 1)) % 2**32
                    server.result = struct.pack(
                        ">HHIHH",
                        getattr(server, "task", task),
                        device.values[drive.TORQUE + task * 100],
                        400,
                        581,
                        getattr(server, "result_code", 0),
                    )
                self.wfile.write(raw)
                continue
            value = device.value(reg) % (1 << (16 * count))
            data = {drive.COUNT: struct.pack(">I", server.count), 0x20C8: server.result}.get(
                reg, value.to_bytes(2 * count, "big")
            )
            self.wfile.write(struct.pack(">HHHBBB", tx, 0, 3 + len(data), unit, fn, len(data)) + data)


class E350ApiTests(unittest.TestCase):
    @property
    def service(self) -> E350Service:
        return required(self.server.e350)

    @property
    def controller(self) -> drive.Controller:
        return required(self.service.controller)

    def robot_fixture(self):
        peer = self.enterContext(FlexivSimulator())
        robot = RobotController(RobotConfig(host="127.0.0.1", port=peer.port))
        robot.connect()
        self.addCleanup(robot.disconnect)
        self.server.connection = Connection(45, robot, True)
        self.addCleanup(self.service.handshake.close)
        self.model = peer.model
        self.model.motor_on = True
        self.model._running_until = time.monotonic() + 60
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 200)
        self.auto = self.service.handshake
        self.device = self.gateway.device

    def arm(
        self, torque=500, timeout_ms=3000, expected=200, action="enable", confirmed=True, cap_steps=False, pickup=None
    ):
        info = self.call("/e350/api/status")[1]
        body = {
            "action": action,
            "revision": info["revision"],
            "robot_revision": info["robot_revision"],
            "torque": torque,
            "angle": 3600,
            "speed": 200,
            "timeout_ms": timeout_ms,
            "confirmed": confirmed,
            "cap_steps": cap_steps,
        }
        if pickup is not None:
            body["pickup"] = pickup
        code, result = self.call("/e350/api/handshake", body)
        self.assertEqual(code, expected, result)
        return body

    def phase(self, phase):
        wait_until(lambda: self.auto.state()["phase"] == phase, timeout=5, message=f"未到达 {phase}")

    def test_auto_handshake_waits_for_control_recovery_and_new_edges_without_a_browser(self):
        self.robot_fixture()
        robot = required(self.server.connection.controller)
        robot.blocked_reason = "控制结果未确认"
        pickup = {"speed": -60, "limit": 150, "duration_ms": 2000}
        self.arm(action="save", pickup=pickup, cap_steps=True)
        wait_until(lambda: "控制已锁定" in self.auto.state()["note"])
        self.model.vision_bits = {32}
        self.assertEqual(self.model.write_log, [])
        robot.blocked_reason = None
        wait_until(lambda: self.auto.state()["req"])
        self.assertEqual(self.auto.state()["phase"], "sync")
        self.assertEqual(self.device.writes, [])
        self.model.vision_bits.clear()
        self.phase("ready")
        robot.blocked_reason = "控制结果未确认"
        self.phase("waiting")
        self.model.vision_bits = {33}
        robot.blocked_reason = None
        wait_until(lambda: self.auto.state()["pickup_req"])
        self.assertEqual(self.auto.state()["phase"], "sync")
        self.assertEqual(self.device.writes, [])
        self.model.vision_bits.clear()
        self.phase("ready")
        self.assertTrue(self.auto.cap_steps)
        self.assertEqual(self.auto.pickup, pickup)
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertTrue(self.auto.state()["ok"])
        self.assertEqual(self.device.writes.count((drive.DI, drive.FORWARD)), 1)

    def test_auto_handshake_restores_saved_targets_after_restart_without_rewriting_them(self):
        self.robot_fixture()
        self.arm(cap_steps=True)
        self.phase("ready")
        self.arm(action="disable")
        service = self.service
        before = service.path.read_bytes()
        with WebServer(0, managed=True, e350_config=service.path) as restarted:
            restored = required(restarted.e350).handshake
            wait_until(lambda: restored.state()["phase"] == "waiting")
            self.assertFalse(restored.enabled)
            self.model.vision_bits = {32}
            restarted.connection = self.server.connection
            wait_until(lambda: restored.state()["req"])
            self.assertEqual(restored.state()["phase"], "sync")
            self.assertEqual(self.device.writes, [])
            self.model.vision_bits.clear()
            wait_until(lambda: restored.state()["phase"] == "ready")
            self.assertTrue(restored.cap_steps)
            self.assertEqual(restored.targets, {"torque": 500, "speed": 200, "angle": 3600})
            self.assertEqual(service.path.read_bytes(), before)

    def test_manual_mode_suspends_automatic_rearming_and_stop_is_not_replayed(self):
        self.robot_fixture()
        self.arm()
        self.phase("ready")
        self.assertEqual(self.call("/e350/manual")[0], 200)
        self.assertTrue(self.auto.enabled)
        self.arm(action="disable")
        self.assertTrue(self.auto.state()["manual_debug"])
        self.model.vision_bits = {32}
        self.service.maintain_handshake(self.server)
        self.assertFalse(self.auto.enabled)
        self.arm(action="auto", confirmed=False, expected=409)
        self.arm(action="auto")
        wait_until(lambda: self.auto.state()["req"])
        self.assertFalse(self.auto.state()["manual_debug"])
        self.assertEqual(self.auto.state()["phase"], "sync")
        self.assertEqual(self.device.writes, [])
        self.model.vision_bits.clear()
        self.phase("ready")
        self.assertEqual(self.call("/e350/api/manual", {"action": "stop"})[0], 200)
        wait_until(lambda: not self.auto.enabled and not self.controller.state()["busy"])
        self.service.maintain_handshake(self.server)
        self.assertFalse(self.auto.enabled)
        self.assertTrue(self.auto.state()["stopped"])
        self.assertEqual(self.device.writes, [(drive.DI, drive.OFF)])

    def test_agv_rejection_keeps_handshake_without_replaying_high_request(self):
        from types import SimpleNamespace

        self.robot_fixture()
        self.arm()
        self.phase("ready")
        status = SimpleNamespace(speed={"is_stop": False}, emergency={"active": False}, navigation={"task_status": 0})
        vehicle = SimpleNamespace(session_connected=True, controller=SimpleNamespace(read_status=lambda: status))
        with patch.object(self.server, "agv_connection", vehicle), self.assertLogs(events.LOG, level="INFO") as logs:
            self.model.vision_bits = {32}
            self.phase("sync")
            self.assertTrue(self.auto.state()["busy"])
            self.assertTrue(self.service.motion_blocked())
            self.arm(action="disable", expected=409)
            status.speed["is_stop"] = True
            time.sleep(0.3)
            self.assertTrue(self.auto.enabled)
            self.assertEqual(self.device.writes, [])
            self.model.vision_bits.clear()
            self.phase("ready")
            self.assertFalse(self.auto.state()["busy"])
            self.model.vision_bits = {32}
            self.phase("done")
            self.assertEqual(self.device.writes.count((drive.DI, drive.FORWARD)), 1)
        entry = next(json.loads(r.getMessage().removeprefix("E350 ")) for r in logs.records if "agv_interlock" in r.getMessage())
        self.assertEqual((entry["stopped"], entry["emergency"], entry["navigation"]), (False, False, 0))

    def test_missing_settings_stop_before_handshake_verification(self):
        self.robot_fixture()
        with patch.object(self.service, "original", None), patch.object(self.auto, "verify") as verify:
            self.arm(expected=409)
            verify.assert_not_called()
        self.assertFalse(self.auto.enabled)
        self.assertEqual(self.device.writes, [])

    def test_stop_during_verification_wins_over_enable(self):
        self.robot_fixture()
        verify = self.auto.verify

        def interrupt(*args):
            verify(*args)
            self.auto.request_stop()

        with patch.object(self.auto, "verify", interrupt):
            self.arm(expected=409)
        self.service.maintain_handshake(self.server)
        self.assertFalse(self.auto.enabled)
        self.assertTrue(self.auto.state()["stopped"])
        self.assertEqual(self.device.writes, [])

    def test_manual_entry_is_verified_and_preserved_for_single_start(self):
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
        device = self.gateway.device
        device.values.update({0xE169: 500, 0xE157: 400, 0xE155: 0})
        state = self.controller.state

        def run(action, code=200, **data):
            req = {"action": action, "revision": state()["revision"], "current": True, **data}
            response, result = self.call("/e350/api/manual", req)
            self.assertEqual(response, code, result)
            if action == "tighten" and code == 200:
                self.call("/e350/api/manual", {"action": "pulse", "revision": result["revision"]})
            wait_until(lambda: not state()["busy"])
            return state()

        self.assertEqual(run("inspect")["first_angle"], 0)
        entry = {"speed": 120, "angle": 3600, "limit": 200}
        settings = {"torque": 500, "angle": 36000, "speed": 200}
        for invalid in ({"limit": 501}, {"speed": 201}, {"angle": 36000}, {"angle": 0}, {"extra": 1}):
            run("tighten", 400, entry={**entry, **invalid}, **settings)
        self.assertFalse(device.writes)
        device.ignore = 0xE155
        self.assertIn("入牙参数读回", run("tighten", entry=entry, **settings)["note"])
        self.assertNotIn((drive.DI, drive.FORWARD), device.writes)
        device.ignore = None
        run("inspect")
        result = run("tighten", entry=entry, **settings)
        self.assertEqual(result["result"]["code"], 0)
        self.assertEqual(device.writes[-3:], [(0xE155, 3600), (drive.DI, drive.FORWARD), (drive.DI, drive.OFF)])
        self.assertEqual(run("inspect")["first_angle"], 3600)
        device.writes.clear()
        run("tighten", entry=entry, **settings)
        self.assertEqual(device.writes, [(drive.DI, drive.FORWARD), (drive.DI, drive.OFF)])

    def test_manual_api_uses_short_http_connection(self):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        self.addCleanup(conn.close)
        conn.request(
            "POST",
            "/e350/api/manual",
            json.dumps({"action": "inspect"}),
            {"X-E350-Action": "1", "Content-Type": "application/json"},
        )
        response = conn.getresponse()
        self.assertEqual(response.getheader("Connection"), "close")
        self.assertRegex(required(response.getheader("X-E350-Trace")), "^[0-9a-f]{16}$")
        response.read()

    def test_manual_pickup_has_no_false_success_or_tightening_log(self):
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
        state = self.controller.state

        def run(action, **data):
            code, result = self.call(
                "/e350/api/manual", {"action": action, "revision": state()["revision"], "current": True, **data}
            )
            self.assertEqual(code, 200, result)
            if action == "pickup":
                self.call("/e350/api/manual", {"action": "pulse", "revision": result["revision"]})
            wait_until(lambda: not state()["busy"])
            return state()

        device = self.gateway.device
        device.values[drive.DI] = 0x8010
        args = {"speed": -60, "limit": 120, "duration_ms": 200}
        device.ignore = 0xE138 + 100
        run("inspect")
        self.assertIn("读回不符", run("pickup", **args)["note"])
        self.assertNotIn((drive.DI, 0x8018), device.writes)
        device.ignore = None
        self.gateway.no_rotation = True
        run("inspect")
        self.assertFalse(run("pickup", **args)["pickup_ok"])
        self.gateway.no_rotation = False
        run("inspect")
        self.assertTrue(run("pickup", **args)["pickup_ok"])
        self.assertEqual(device.writes[-4:], [(drive.DI, 0x8018), (drive.DI, 0x8010)] * 2)
        self.assertEqual(self.store.query("")["total"], 0)

    def test_pickup_held_until_release_separate_feedback_and_no_rewrite(self):
        self.robot_fixture()
        pickup = {"speed": -60, "limit": 150, "duration_ms": 2000}
        self.model.vision_bits = {33}
        self.arm(pickup=pickup)
        wait_until(lambda: self.auto.state()["pickup_req"])
        self.assertFalse(self.device.writes)
        self.model.vision_bits = set()
        self.phase("ready")
        for i in range(2):
            self.model.vision_bits = {33}
            wait_until(lambda: self.controller.state().get("rpm") == -60)
            self.assertTrue(self.model.coils[99])
            self.assertFalse(self.model.coils[100])
            time.sleep(0.18)
            self.assertEqual(self.device.writes.count((drive.DI, 0x8008)), i + 1)
            self.model.vision_bits = set()
            self.phase("done")
            self.assertEqual(self.model.write_log[-3:], [(5, 101, (1,)), (5, 99, (0,)), (5, 100, (1,))])
            self.assertFalse(self.auto.state()["done"])
            self.assertTrue(self.auto.state()["pickup_ok"])
            self.phase("ready")
        self.assertEqual(
            self.device.writes, [(0xE139, 150), (0xE138, 65536 - 60)] + [(drive.DI, 0x8008), (drive.DI, drive.OFF)] * 2
        )
        self.assertEqual(self.store.query("")["total"], 0)
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertTrue(self.auto.state()["ok"])
        self.assertFalse(self.auto.state()["pickup_ok"])
        self.model.vision_bits = set()
        self.phase("ready")
        self.arm(action="disable")
        restarted = E350Service(self.service.path)
        self.addCleanup(restarted.close)
        self.assertFalse(restarted.handshake.enabled)
        self.assertEqual(restarted.handshake.state()["pickup"], pickup)

    def test_pickup_conflict_limits_timeout_and_no_retrigger(self):
        self.robot_fixture()
        pickup = {"speed": -80, "limit": 180, "duration_ms": 250}
        for changes in ({"speed": 0}, {"speed": -2000}, {"limit": 2000}):
            self.arm(pickup={**pickup, **changes}, expected=400)
        self.arm(pickup=pickup)
        self.phase("ready")
        self.model.vision_bits = {32, 33}
        self.phase("sync")
        self.model.vision_bits = {33}
        time.sleep(0.2)
        self.assertFalse(self.device.writes)
        self.model.vision_bits = set()
        self.phase("ready")
        self.model.vision_bits = {33}
        self.phase("done")
        self.assertFalse(self.auto.state()["pickup_ok"])
        self.assertIn("超时", self.auto.state()["note"])
        time.sleep(0.3)
        self.assertEqual(self.device.writes[-2:], [(drive.DI, 0x8008), (drive.DI, drive.OFF)])
        self.assertEqual(self.device.writes.count((drive.DI, 0x8008)), 1)

    def test_pickup_lost_stop_retains_busy_without_done(self):
        self.robot_fixture()
        self.gateway.stuck = True
        self.arm(pickup={"speed": -50, "limit": 200, "duration_ms": 1500})
        self.phase("ready")
        self.model.vision_bits = {33}
        wait_until(lambda: self.controller.state().get("rpm") == -50)
        self.model.vision_bits = set()
        self.phase("fault")
        self.assertTrue(self.auto.state()["pickup_busy"])
        self.assertFalse(self.auto.state()["pickup_done"])
        self.assertFalse(self.auto.state()["pickup_ok"])

    def test_robot_handshake_current_slot_latch_ack_and_restart(self):
        self.robot_fixture()
        self.device.values.update({k + 100: v for k, v in self.device.values.items() if k >= drive.TORQUE})
        self.model.vision_bits = {32}
        self.enterContext(patch("mddriver.e350.handshake.ACK_TIMEOUT", 0.18))
        self.device.values[drive.DI] = 0x8010
        body = self.arm()
        wait_until(lambda: self.auto.state()["req"])
        self.assertEqual(self.model.write_log, [])
        self.assertEqual(self.device.writes, [])
        self.assertEqual(self.call("/e350/api/handshake", body)[0], 409)
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 409)
        self.assertEqual(self.call("/e350/api/manual", {"action": "inspect"})[0], 409)
        self.model.vision_bits = set()
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("ack_timeout")
        self.assertTrue(self.auto.state()["ok"])
        self.assertEqual(self.device.writes, [(drive.DI, 0x8011), (drive.DI, 0x8010)])
        self.assertEqual(self.store.query("")["total"], 1)
        row = self.store.query("")["rows"][0]
        self.assertEqual(row["source"], "robot")
        self.assertIsNone(row["driver_task_id"])
        self.assertEqual(len(row["attempt_id"]), 32)
        self.model.vision_bits = set()
        self.phase("ready")
        self.assertEqual(
            self.model.write_log,
            [
                (5, 97, (0,)),
                (5, 98, (0,)),
                (5, 96, (0,)),
                (5, 96, (1,)),
                (5, 98, (1,)),
                (5, 96, (0,)),
                (5, 97, (1,)),
                (5, 97, (0,)),
                (5, 98, (0,)),
            ],
        )
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertEqual(self.gateway.count, 22)
        self.model.vision_bits = set()
        self.phase("ready")
        self.arm(action="disable")
        self.assertFalse(self.auto.enabled)
        restarted = E350Service(self.service.path)
        self.addCleanup(restarted.close)
        self.assertEqual((restarted.handshake.targets["angle"], restarted.handshake.timeout_ms), (3600, 3000))
        self.assertFalse(restarted.handshake.enabled)

    def test_robot_handshake_invalid_results_and_limits(self):
        self.robot_fixture()
        self.arm(0, expected=422)
        self.arm(1400, expected=400)
        self.arm(timeout_ms=999, expected=422)
        self.arm(confirmed=False, expected=409)
        self.device.values[drive.MODE] = 0
        self.arm(expected=400)
        self.device.values[drive.MODE] = 1
        self.arm()
        self.phase("ready")
        self.device.values[0xE157] = 1250
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertFalse(self.auto.state()["ok"])
        self.assertEqual(self.device.writes, [])
        self.device.values[0xE157] = 500
        for increment, task, code in ((0, 0, 0), (2, 0, 0), (1, 1, 0), (1, 0, 1)):
            self.model.vision_bits = set()
            self.phase("ready")
            self.gateway.increment, self.gateway.task, self.gateway.result_code = increment, task, code
            self.model.vision_bits = {32}
            self.phase("done")
            self.assertFalse(self.auto.state()["ok"])
            self.assertFalse(self.auto.state()["busy"])
        self.assertEqual(self.device.writes.count((drive.DI, drive.FORWARD)), 4)

    def test_robot_handshake_timeout_and_withdrawal(self):
        self.robot_fixture()
        self.gateway.running = True
        self.device.values[0xE135] = 20000
        self.arm(timeout_ms=1000)
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertIn("超时", self.auto.state()["note"])
        self.assertFalse(self.auto.state()["ok"])
        self.model.vision_bits = set()
        self.phase("ready")
        self.model.vision_bits = {32}
        wait_until(lambda: len(self.device.writes) >= 3)
        self.model.vision_bits = set()
        self.phase("ready")
        self.assertEqual(self.device.writes, [(drive.DI, drive.FORWARD), (drive.DI, drive.OFF)] * 2)
        self.assertEqual(self.model.write_log.count((5, 97, (1,))), 1)

    def test_robot_handshake_failure_to_stop_never_sets_done(self):
        self.robot_fixture()
        self.gateway.stuck = True
        self.arm()
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("fault")
        self.assertTrue(self.auto.state()["busy"])
        self.assertFalse(self.auto.state()["done"])
        self.assertTrue(self.controller.state()["uncertain"])
        self.arm(expected=409)
        self.assertEqual(self.model.write_log[-1], (5, 96, (1,)))

    def test_robot_handshake_pause_while_running_stops_and_inhibits(self):
        self.robot_fixture()
        self.gateway.running = True
        self.arm()
        self.phase("ready")
        self.model.vision_bits = {32}
        wait_until(lambda: bool(self.device.writes))
        self.assertTrue(self.service.motion_blocked())
        self.assertEqual(self.call("/api/tasks/resume", {})[0], 409)
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 409)
        self.model.paused = True
        self.phase("fault")
        self.assertEqual(self.device.writes, [(drive.DI, drive.FORWARD), (drive.DI, drive.OFF)])
        self.assertNotIn((5, 97, (1,)), self.model.write_log)

    def test_robot_handshake_angle_readback_and_stale_settings(self):
        self.robot_fixture()
        self.device.values[0xE13A] = 8000
        self.device.ignore = 0xE13A
        request = self.arm(action="save")
        self.assertFalse(self.auto.enabled)
        self.assertEqual(self.call("/e350/api/handshake", request)[0], 409)
        self.arm()
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertFalse(self.auto.state()["ok"])
        self.assertEqual(self.device.writes, [(0xE13A, 3600)])
        self.assertIn("读回不符", self.auto.state()["note"])
        self.assertTrue(self.service.motion_blocked())
        self.assertEqual(self.call("/api/tasks/resume", {})[0], 409)

    def test_robot_handshake_stops_on_session_loss_and_requires_new_low(self):
        self.robot_fixture()
        self.gateway.running = True
        self.arm()
        self.phase("ready")
        self.model.vision_bits = {32}
        wait_until(lambda: bool(self.device.writes))
        with self.server.operation:
            required(self.server.connection.controller).disconnect()
        self.phase("fault")
        self.assertEqual(self.device.writes[-1], (drive.DI, drive.OFF))
        self.assertNotIn((5, 97, (1,)), self.model.write_log)
        self.arm(expected=409)
        required(self.server.connection.controller).connect()
        self.arm()
        wait_until(lambda: self.auto.state()["req"])
        self.assertEqual(self.auto.state()["phase"], "sync")
        self.assertEqual(len(self.device.writes), 2)

    def test_lan_switch_direct_torque_and_angle_readback_1400(self):
        from ipaddress import IPv4Network

        service = self.service
        service.operator = "192.0.2.1"
        service.lan = IPv4Network("127.0.0.0/24")
        config = self.settings()
        config["control"].update(torque_min_nm="1.400", torque_max_nm="1.400", max_rpm=300)
        self.assertEqual(self.call("/e350/api/connection", config)[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
        device = self.gateway.device
        device.values.update({drive.MODE: 0, drive.DI: 0x8020, 0x20F1: 0x9C00, drive.TORQUE: 2520, drive.SPEED: 1000})
        device.values.update({k + 200: v for k, v in device.values.items() if k >= drive.TORQUE})

        def send(action, **data):
            state = required(service.controller).state
            url = "/e350/api/manual"
            code, result = self.call(url, dict(data, action=action, revision=state()["revision"]))
            self.assertEqual(code, 200, result)
            if action in drive.WRITES:
                self.assertEqual(self.call(url, {"action": "pulse", "revision": result["revision"]})[0], 200)
            wait_until(lambda: not state()["busy"])
            return state()

        self.assertEqual(send("inspect")["mode"], 0)
        self.assertEqual(send("switch")["mode"], 1)
        self.assertEqual(send("inspect", current=True)["task"], 2)
        self.assertNotIn(drive.DI, [reg for reg, _ in device.writes])
        self.assertEqual(send("tighten", current=True, torque=1400, angle=72123, speed=300)["result"]["torque"], 1.4)
        self.assertEqual(
            device.writes,
            [
                (drive.MODE, 1),
                (drive.TORQUE + 200, 1400),
                (drive.SPEED + 200, 300),
                (0xE13A + 200, 72123),
                (drive.DI, 0x8021),
                (drive.DI, 0x8020),
            ],
        )
        self.assertIn(16, self.gateway.functions)

    def test_browser_diagnostics_and_rejection_cannot_actuate_or_log_free_text(self):
        trace = "0123456789abcdef"
        headers = {"X-E350-Trace": trace}
        with self.assertLogs(events.LOG, level="INFO") as logs:
            for stage in ("dialog", "confirmed"):
                code, _ = self.call("/e350/api/diagnostic", {"action": "tighten", "stage": stage}, headers)
                self.assertEqual(code, 200)
            invalid = {"action": "tighten", "stage": "private-test-string"}
            self.assertEqual(self.call("/e350/api/diagnostic", invalid, headers)[0], 422)
            self.assertEqual(self.call("/e350/api/manual", invalid, headers)[0], 403)
        self.assertFalse(self.gateway.device.writes)
        self.assertNotIn("private-test-string", str(logs.output))
        data = [json.loads(r.getMessage().removeprefix("E350 ")) for r in logs.records]
        matching = [row for row in data if row["trace"] == trace]
        self.assertEqual([r["stage"] for r in matching if r["event"] == "browser"], ["dialog", "confirmed"])
        self.assertEqual([r["http"] for r in matching if r["event"] == "rejected"], [422, 403])

    def test_direct_start_at_600_with_original_first_step_at_1000(self):
        logs = self.enterContext(self.assertLogs(events.LOG, level="INFO"))
        config = self.settings()
        config["control"].update(torque_min_nm="1.400", torque_max_nm="1.400", max_rpm=600)
        self.assertEqual(self.call("/e350/api/connection", config)[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
        device = self.gateway.device
        device.values.update(
            {
                0x20F1: 39936,
                drive.TORQUE: 1400,
                drive.SPEED: 600,
                0xE13A: 36000,
                drive.FIRST_SPEED: 1000,
                0xE157: 1120,
                0xE15F: 1120,
                0xE160: 1400,
                drive.THIRD_SPEED: 200,
                0xE169: 1400,
                0xE16A: 1400,
                0xE135: 20000,
            }
        )
        state = self.controller.state

        def submit(action, **kwargs):
            code, result = self.call("/e350/api/manual", dict(kwargs, action=action, revision=state()["revision"]))
            self.assertEqual(code, 200, result)
            if action == "tighten":
                self.assertEqual(
                    self.call("/e350/api/manual", {"action": "pulse", "revision": result["revision"]})[0], 200
                )
            wait_until(lambda: not state()["busy"])
            return state()

        target = {"current": True, "torque": 1400, "angle": 36000, "speed": 600}
        self.assertEqual(submit("inspect", current=True)["first_speed"], 1000)
        self.assertIn("1000 rpm", submit("tighten", **target)["note"])
        self.assertFalse(device.writes)
        device.ignore = drive.FIRST_SPEED
        submit("inspect", current=True)
        self.assertIn("读回", submit("tighten", cap_steps=True, **target)["note"])
        self.assertEqual(device.writes, [(drive.FIRST_SPEED, 600)])
        device.ignore = None
        submit("inspect", current=True)
        result = submit("tighten", cap_steps=True, **target)
        self.assertEqual(result["result"]["torque"], 1.4)
        self.assertEqual(result["third_speed"], 200)
        required(self.controller.worker).join(2)
        data = [json.loads(r.getMessage().removeprefix("E350 ")) for r in logs.records]
        rows = [r for r in data if r["trace"] == result["trace"]]
        for event in ("request", "accepted", "first_heartbeat", "feedback", "counter", "recorded", "finished"):
            self.assertIn(event, [r["event"] for r in rows])
        for event in ("write_sent", "write_ack"):
            self.assertEqual(
                [(r["register"], r["value"]) for r in rows if r["event"] == event],
                [("0xE154", 600), ("0x2098", drive.FORWARD), ("0x2098", drive.OFF)],
            )
        self.assertIn(("0xE154", 600), [(r["register"], r["value"]) for r in rows if r["event"] == "readback"])
        self.assertEqual(
            device.writes[1:], [(drive.FIRST_SPEED, 600), (drive.DI, drive.FORWARD), (drive.DI, drive.OFF)]
        )
        self.assertEqual(self.store.query("")["total"], 1)

    def test_robot_handshake_limits_faster_steps_only_when_confirmed(self):
        self.robot_fixture()
        self.device.values.update({drive.FIRST_SPEED: 150, drive.THIRD_SPEED: 800})
        self.arm(cap_steps=True)
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertTrue(self.auto.state()["ok"])
        self.assertEqual(
            self.device.writes, [(drive.THIRD_SPEED, 200), (drive.DI, drive.FORWARD), (drive.DI, drive.OFF)]
        )
        self.assertEqual(self.device.values[drive.FIRST_SPEED], 150)

    def test_robot_handshake_applies_changed_targets_only(self):
        self.robot_fixture()
        self.device.values.update({drive.SPEED: 400, 0xE13A: 7500})
        self.arm(650)
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertTrue(self.auto.state()["ok"])
        self.assertEqual(
            self.device.writes,
            [(drive.TORQUE, 650), (drive.SPEED, 200), (0xE13A, 3600), (drive.DI, drive.FORWARD), (drive.DI, drive.OFF)],
        )
        self.model.vision_bits = set()
        self.phase("ready")
        self.model.vision_bits = {32}
        self.phase("done")
        self.assertEqual(self.device.writes[5:], [(drive.DI, drive.FORWARD), (drive.DI, drive.OFF)])

    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.gateway = self.enterContext(Gateway(("127.0.0.1", 0), SimulatedE350))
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
        self.store = required(self.service.store)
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

    def test_defaults_are_prefilled_without_arming_and_saved_across_restart(self):
        info = self.call("/e350/api/status")[1]
        self.assertEqual(info["defaults"], {
            "pickup": {"speed": -200, "limit": 800, "duration_ms": 3000},
            "entry_enabled": True,
            "entry": {"speed": 200, "angle": 7200, "limit": 800},
            "torque": 1400, "angle": 72000, "speed": 600, "free_duration_ms": 4000,
            "bounds": {"torque_min_nm": "1.400", "torque_max_nm": "1.400", "max_rpm": 2000},
        })
        self.assertIsNone(info["handshake"]["torque"])
        self.assertIsNone(info["handshake"]["pickup"])
        self.assertFalse(info["handshake"]["enabled"])
        code, info = self.call("/e350/api/connection", self.settings())
        self.assertEqual(code, 200)
        body = {
            "action": "save", "revision": info["revision"], "torque": 900, "speed": 480, "angle": 18500,
            "timeout_ms": 9000, "pickup": {"speed": -90, "limit": 450, "duration_ms": 2300},
            "pickup_enabled": False, "manual_entry": {"speed": 145, "limit": 400, "angle": 4215},
            "free_duration_ms": 1550,
        }
        code, saved = self.call("/e350/api/handshake", body)
        self.assertEqual(code, 200, saved)
        self.assertIsNone(saved["handshake"]["pickup"])
        self.assertEqual(saved["defaults"]["pickup"], body["pickup"])
        self.assertEqual(saved["defaults"]["entry"], body["manual_entry"])
        self.assertEqual(saved["defaults"]["free_duration_ms"], 1550)
        self.assertEqual(saved["defaults"]["bounds"]["max_rpm"], 500)
        self.assertEqual(self.call("/e350/api/handshake", body)[0], 409)
        service = self.service
        stored = tomllib.loads(service.path.read_text())
        self.assertEqual(stored["manual_entry_angle"], 4215)
        self.assertEqual(stored["robot_angle"], 18500)
        self.assertFalse(stored["robot_pickup_enabled"])
        restarted = E350Service(service.path)
        self.addCleanup(restarted.close)
        self.assertEqual(restarted.info()["defaults"], saved["defaults"])
        self.assertIsNone(restarted.handshake.pickup)
        self.assertEqual(restarted.handshake.targets, {"torque": 900, "speed": 480, "angle": 18500})
        # Older clients omit manual fields and still opt into pickup by supplying its parameters.
        legacy = {k: v for k, v in body.items() if k not in ("pickup_enabled", "manual_entry", "free_duration_ms")}
        legacy["revision"] = saved["revision"]
        code, result = self.call("/e350/api/handshake", legacy)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["defaults"], saved["defaults"])
        self.assertEqual(result["handshake"]["pickup"], body["pickup"])
        code, result = self.call("/e350/api/handshake", {**legacy, "revision": result["revision"], "manual_entry": None})
        self.assertEqual(code, 200)
        self.assertFalse(result["defaults"]["entry_enabled"])
        self.assertEqual(result["defaults"]["entry"], body["manual_entry"])
        self.assertEqual(self.gateway.device.writes, [])

    def test_invalid_process_defaults_do_not_change_file_or_station_limits(self):
        code, info = self.call("/e350/api/connection", self.settings())
        self.assertEqual(code, 200)
        original = self.service.path.read_bytes()
        body = {
            "action": "save", "revision": info["revision"], "torque": 900, "speed": 400, "angle": 18000,
            "timeout_ms": 9000,
        }
        entry = {"speed": 150, "angle": 7000, "limit": 600}
        for changes, expected in (
            ({"manual_entry": {**entry, "speed": 401}}, 400),
            ({"manual_entry": {**entry, "angle": 18000}}, 400),
            ({"manual_entry": {**entry, "limit": 901}}, 400),
            ({"pickup_enabled": True}, 400),
            ({"free_duration_ms": 5001}, 422),
            ({"manual_entry": {**entry, "speed": True}}, 422),
            ({"torque": 1400, "speed": 600}, 400),
        ):
            self.assertEqual(self.call("/e350/api/handshake", {**body, **changes})[0], expected)
        self.assertTrue(self.service.path.read_bytes() == original)
        self.assertEqual(self.service.info()["defaults"], info["defaults"])
        self.assertEqual(self.gateway.device.writes, [])

    def test_manual_page_shares_live_controls_without_starting_the_device(self):
        manual = self.call("/e350/manual")[1]
        self.assertIn("真机操作".encode(), manual)
        self.assertIn(b"e350-pause", manual)
        for page in (manual, self.call("/tasks")[1]):
            self.assertIn(b'src="/e350.js"', page)
            for field in ("inspect", "tighten", "loosen", "free", "halt", "confirmBox", "history", "auto-save",
                          "prepare", "setup-control", "min", "max", "entry-on", "pickup-speed", "duration"):
                self.assertEqual(page.count(f'id="e350-{field}"'.encode()), 1)
            self.assertNotIn("模拟调试".encode(), page)
        self.assertIn('href="/e350/manual">手动调试'.encode(), self.call("/e350/history")[1])
        for path in ("/e350/manual.js", "/e350/manual.css", "/e350/panel.html"):
            self.assertEqual(self.call(path)[0], 404)
        self.assertTrue(all(fc == 3 for fc in self.gateway.functions))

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
        self.service.admin = None
        self.assertEqual(self.call(url, clear, admin)[0], 403)

    def test_manual_motion_requires_idle_queue_and_blocks_resume(self):
        from unittest.mock import Mock

        controller = Mock()
        controller.state.return_value = {"busy": True, "uncertain": False}
        with patch.object(self.service, "controller", controller):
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
            service.update(ConnectionSettings.model_validate({**params, "unit": 127}), True)
        self.assertFalse(service.path.exists())
        service.update(ConnectionSettings.model_validate({**params, "unit": 5}), True)
        self.assertEqual(required(service.recorder).units, [5])
        self.assertIsNone(service.controller)
        service.close()
        service.path.write_text(service.path.read_text() + 'database="first.sqlite3"\n')
        loaded = E350Service(service.path)
        self.addCleanup(loaded.close)
        self.assertEqual(loaded.info()["config"], service.info()["config"])
        self.assertEqual(required(loaded.recorder).units, [5])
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

    def test_forwarded_port_requires_explicit_loopback_and_same_origin(self):
        host = "127.0.0.1:18082"
        path = "/e350/api/status"
        headers = {"Host": host}
        with patch.object(self.server, "loopback_port", None):
            self.assertEqual(self.call(path, headers=headers)[0], 403)
        with patch.object(self.server, "loopback_port", 18082):
            self.assertIsNone(self.server.allowed_host("192.0.2.1", [host], "127.0.0.1", 8082))
            self.assertIsNone(self.server.allowed_host("127.0.0.1", [host], "192.0.2.1", 8082))
            self.assertEqual(self.call(path, headers={"Host": "127.0.0.1:18083"})[0], 403)
            self.assertTrue(self.call(path, headers=headers)[1]["can_authorize"])
            for origin, expected in (("http://foreign.invalid", 403), ("http://" + host, 200)):
                response = self.call("/e350/api/recording", [1], {**headers, "Origin": origin})
                self.assertEqual(response[0], expected)

    def test_e350_lan_uses_client_address_for_configuration_and_control(self):
        with patch.dict(os.environ, {"MDDRIVER_E350_LAN": "192.168.0.0/24"}):
            setup = E350Service()
        self.addCleanup(setup.close)
        self.assertTrue(setup.in_lan("192.168.0.75"))
        self.assertTrue(setup.in_lan("192.168.0.199"))
        self.assertFalse(setup.in_lan("192.168.1.75"))
        with patch.dict(os.environ, {"MDDRIVER_E350_LAN": "0.0.0.0/0"}), self.assertRaises(ValueError):
            E350Service()
        service = self.service
        params = self.settings()
        with patch.object(service, "operator", "192.0.2.1"), patch.object(service, "lan", setup.lan):
            spoof = {"X-Forwarded-For": "192.168.0.75"}
            self.assertFalse(self.call("/e350/api/status", headers=spoof)[1]["can_configure"])
            self.assertEqual(self.call("/e350/api/connection", params, spoof)[0], 403)
            self.assertEqual(self.call("/e350/api/disconnect", {"revision": service.revision}, spoof)[0], 403)
            with patch.object(service, "in_lan", return_value=True):
                code, info = self.call("/e350/api/connection", params)
                self.assertEqual(code, 200)
                self.assertTrue(info["can_configure"] and info["can_authorize"] and info["live"])
                self.assertEqual(self.call("/e350/api/recording", [1, 2])[0], 200)
                self.assertEqual(self.call("/e350/api/manual/state")[0], 200)
                self.assertEqual(self.call("/e350/api/manual", {"action": "tighten"})[0], 409)
                self.assertEqual(self.call("/e350/api/disconnect", {"revision": info["revision"]})[0], 200)
            self.assertEqual(self.call("/e350/api/manual/state", headers=spoof)[0], 403)

    def test_reconfigure_validation_and_authorization(self):
        params = self.settings()
        url = "/e350/api/connection"
        service = self.service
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
        required(service.controller).update(uncertain=True)
        self.assertEqual(self.call(url, params)[0], 409)
        required(service.controller).update(uncertain=False)
        code, info = self.call(url, params)
        self.assertEqual(code, 200)
        self.assertIsNone(info["control"])
        self.assertFalse(tomllib.loads(service.path.read_text())["manual"])
        self.assertEqual(required(service.recorder).units, [3])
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
        row = self.store.query("")["rows"][0]
        self.assertEqual(row["source"], "manual")
        self.assertIsNone(row["driver_task_id"])
        self.assertEqual(len(row["attempt_id"]), 32)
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

    def command(self, action, code=200, **body):
        ctrl = self.controller
        rev = ctrl.state()["revision"]
        status, data = self.call("/e350/api/manual", {"action": action, "revision": rev, **body})
        self.assertEqual(status, code, data)
        if code != 200:
            return data
        if action != "inspect":
            self.assertEqual(self.call("/e350/api/manual", {"action": "pulse", "revision": data["revision"]})[0], 200)
        wait_until(lambda: not ctrl.state()["busy"])
        return ctrl.state()

    def enable(self):
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)

    def test_parameter_map_tcp_timeouts_and_read_only_diagnostics(self):
        url = "/e350/api/connection"
        s = self.settings()
        self.assertEqual(self.call(url, dict(s, poll_ms=10))[0], 400)
        self.assertEqual(self.call(url, dict(s, response_ms=60000))[0], 400)
        changed = {"idle_ms": 0, "poll_ms": 650, "connect_ms": 350, "response_ms": 500}
        code, info = self.call(url, {**s, **changed})
        self.assertEqual(code, 200)
        for key, value in changed.items():
            self.assertEqual(info["config"][key], value)
            self.assertEqual(tomllib.loads(self.service.path.read_text())[key], value)
        self.assertEqual(self.service.monitor.timeout, 0.5)
        base = "/e350/api/parameters"
        groups = self.call(base)[1]["groups"]
        self.assertEqual(len(groups), 7)
        for group in groups:
            resp = self.call(base + "?group=" + group["id"] + "&task=15")[1]
            self.assertEqual(len(resp["values"]), len(group["fields"]))
        self.assertEqual(self.call(base + "?group=basic&task=16")[0], 422)
        self.assertEqual(self.call(base + "?group=unknown")[0], 400)
        self.assertEqual(self.gateway.device.writes, [])
        self.assertIsNone(self.service.monitor.sock)

    def test_typed_parameter_writes_stale_read_and_confirmation(self):
        self.enable()
        device = self.gateway.device

        def update(group, key, before, value, code=200, task=0):
            return self.command(
                "configure", code, task=task, group=group, before={key: before}, values={key: value}, confirmed=True
            )

        update("basic", "angle", 0, 3600001, 400)
        update("system", "mode", 0, 1, 400)
        update("basic", "speed", 0, 0, 400)
        update("basic", "torque", 0, 1200, 400)
        update("steps", "seat", 0, 49)
        update("calibration", "offset", 0, -101)
        update("basic", "torque", 400, 650)
        update("basic", "torque", 500, 500)
        self.assertEqual(device.writes, [])
        self.assertEqual(update("basic", "angle", 0, 360000, task=2)["status"], "参数已核对")
        self.assertIn(16, self.gateway.functions)
        update("calibration", "offset", 0, -100)
        self.assertEqual(self.call("/e350/api/parameters?group=calibration")[1]["values"]["offset"], -100)
        update("system", "rs485", 0, 6)
        update("home", "position", 0, 3590)
        update("steps", "seat", 0, 100)
        self.assertEqual(
            device.writes, [(0xE13A + 200, 360000), (0xE008, 65436), (0xE065, 6), (0xE01B, 3590), (0xE15F, 100)]
        )

    def test_nonzero_task_motion_and_system_commands(self):
        self.enable()
        device = self.gateway.device
        device.values.update({0xE138: 120, 0xE139: 700, 0xE186: -80, 0xE187: 2500, 0xE189: 500})
        device.values.update({reg + 1500: value for reg, value in device.values.items() if reg >= 0xE12C})
        view = self.command("inspect", task=15)
        self.assertEqual(len(view["reverse_steps"]), 2)
        self.command("tighten", 400, task=0, torque=600, speed=250)
        done = self.command("tighten", task=15, torque=600, speed=250)
        self.assertEqual(done["status"], "拧紧正常")
        self.assertEqual(self.store.query("")["rows"][0]["number"], 15)
        self.assertEqual(device.writes[-2:], [(drive.DI, 0x80F1), (drive.DI, 0x80F0)])
        self.command("inspect", task=15)
        self.command("free", 400, task=15, duration_ms=99999)
        self.assertEqual(self.command("free", task=15, duration_ms=200)["status"], "动作结束")
        self.assertEqual(device.writes[-2:], [(drive.DI, 0x80F8), (drive.DI, 0x80F0)])
        self.command("inspect", task=15)
        device.values[0xE189 + 1500] = 600
        self.assertEqual(self.command("loosen", task=15)["status"], "未启动")
        self.command("inspect")
        self.command("switch_io", confirm="IO")
        self.assertEqual(device.values[drive.MODE], 0)
        self.command("inspect")
        self.command("switch")
        self.assertEqual(device.values[drive.MODE], 1)
        self.command("reset", confirm="RESET")
        self.command("factory", 400, confirm="yes")
        self.command("factory", confirm="RESTORE FACTORY")
        self.assertEqual(device.writes[-2:], [(0x2005, 1), (0x2004, 256)])

    def test_disconnect_stays_offline_until_verified_reconnect(self):
        self.enable()
        path = "/e350/api/status"
        initial = self.call(path)[1]
        revision = {"revision": initial["revision"]}
        self.assertEqual(self.call("/e350/api/disconnect", revision)[0], 200)
        self.assertEqual(self.call("/e350/api/disconnect", revision)[0], 409)
        self.assertFalse(self.call(path)[1]["live"])
        self.assertEqual(self.call("/e350/api/metrics")[0], 409)
        self.assertEqual(self.call("/e350/api/manual", {"action": "stop"})[0], 403)
        self.assertEqual(self.call("/e350/api/history")[0], 200)
        service = self.service
        self.assertIsNone(service.monitor.sock)
        self.assertFalse(tomllib.loads(service.path.read_text())["enabled"])
        offline = self.call(path)[1]
        code, current = self.call("/e350/api/connection", {**offline["config"], "revision": offline["revision"]})
        self.assertEqual(code, 200)
        self.assertTrue(current["live"])
        self.assertFalse(current["control"]["ready"])
        self.assertEqual(set(self.gateway.functions), {3})
