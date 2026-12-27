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
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pymodbus.constants import ExcCodes

from mddriver.config import RobotConfig
from mddriver.e350 import drive, events
from mddriver.e350.routes import ConnectionSettings
from mddriver.e350.service import E350Service
from mddriver.robot import RobotController
from mddriver.web import Connection, WebServer
from tests.modbus_peer import FlexivSimulator
from tests.test_e350_drive import Device
from tests.test_fastapi_sse import wait_until
from tests.test_stop_recheck import sample as agv_sample

PAYLOAD = struct.pack(">HHIHH", 0, 712, 400, 581, 0)


class SimulatedE350(StreamRequestHandler):
    def handle(self):
        while raw := self.rfile.read(12):
            tx, _, _, unit, fn, reg, count = struct.unpack(">HHHBBHH", raw)
            self.server.functions.append(fn)
            device = self.server.device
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
                    device.values[drive.DO] = int(getattr(self.server, "stuck", False))
                    device.values[drive.RPM] = 0
                if reg == drive.DI and count & 15 == 8 and not getattr(self.server, "no_rotation", False):
                    device.values[drive.RPM] = device.values.get(0xE138 + ((count >> 4) & 15) * 100, 0)
                if reg == drive.DI and count & 15 == 1:
                    task = (count >> 4) & 15
                    device.values[drive.DO] = (
                        1 if getattr(self.server, "running", False) else getattr(self.server, "finish_do", 2)
                    )
                    self.server.count = (self.server.count + getattr(self.server, "increment", 1)) % 2**32
                    self.server.result = struct.pack(
                        ">HHIHH",
                        getattr(self.server, "task", task),
                        getattr(self.server, "result_torque", device.values[drive.TORQUE + task * 100]),
                        400,
                        581,
                        getattr(self.server, "result_code", 0),
                    )
                self.wfile.write(raw)
                continue
            if reg in getattr(self.server, "unsupported", ()):
                self.wfile.write(struct.pack(">HHHBBB", tx, 0, 3, unit, fn | 0x80, 2))
                continue
            value = device.value(reg) % (1 << (16 * count))
            data = {drive.COUNT: struct.pack(">I", self.server.count), 0x20C8: self.server.result}.get(
                reg, value.to_bytes(2 * count, "big")
            )
            self.wfile.write(struct.pack(">HHHBBB", tx, 0, 3 + len(data), unit, fn, len(data)) + data)


class E350ApiTests(unittest.TestCase):
    def robot_fixture(self, *, max_nm="1.000"):
        peer = self.enterContext(FlexivSimulator())
        robot = RobotController(RobotConfig(host="127.0.0.1", port=peer.port))
        robot.connect()
        self.addCleanup(robot.disconnect)
        self.server.connection = Connection(45, robot, True)
        self.addCleanup(self.server.e350.handshake.close)
        self.model = peer.model
        self.model.motor_on = True
        self.model._running_until = time.monotonic() + 60
        settings = self.settings()
        settings["control"]["torque_max_nm"] = max_nm
        self.assertEqual(self.call("/e350/api/connection", settings)[0], 200)
        self.auto = self.server.e350.handshake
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

    def test_handshake_polls_both_coils_on_existing_session_despite_stale_hr204(self):
        self.robot_fixture()
        robot = self.server.connection.controller
        session = robot._session
        self.enterContext(patch.object(robot, "_client", side_effect=AssertionError("unexpected second connection")))
        reads = self.enterContext(patch.object(session, "read_coils", wraps=session.read_coils))
        self.model.vision_bits = {33}  # HR204 stays at 2 for the entire test.
        self.model.coils.update({32: False, 33: False})
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        wait_until(lambda: self.auto.state()["pickup_req"] is not None)
        self.assertFalse(self.auto.state()["pickup_req"])
        self.phase("ready")
        self.assertFalse(self.device.writes)
        self.model.coils[32] = True
        self.phase("done")
        self.assertTrue(self.auto.state()["req"])
        self.assertTrue(self.auto.state()["ok"])
        self.model.coils[32] = False
        self.phase("ready")
        self.model.coils[33] = True
        wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60)
        self.model.coils[33] = False
        self.phase("done")
        self.assertTrue(self.auto.state()["pickup_ok"])
        self.assertIs(robot._session, session)
        self.assertGreaterEqual(reads.call_count, 3)
        self.assertEqual({c.args for c in reads.call_args_list}, {(32, 2)})

    def test_tightening_only_ignores_coil_33_and_never_falls_back_on_fc01_error(self):
        self.robot_fixture()
        self.model.coils[33] = True
        self.arm()
        self.phase("ready")
        self.assertIs(self.auto.state()["req"], False)
        self.assertIsNone(self.auto.state()["pickup_req"])
        with patch.object(self.model, "read_coils", return_value=ExcCodes.ILLEGAL_ADDRESS):
            self.model.vision_bits = {32}
            self.phase("fault")
        self.assertIsNone(self.auto.state()["req"])
        self.assertFalse(self.device.writes)
        self.assertEqual(self.model.write_log, [(5, 97, (0,)), (5, 98, (0,)), (5, 96, (0,))])

    def test_pickup_coil_read_error_is_not_a_release_or_a_cached_request(self):
        self.robot_fixture()
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        self.phase("ready")
        self.model.coils[33] = True
        wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60)
        with patch.object(self.model, "read_coils", return_value=ExcCodes.ILLEGAL_ADDRESS):
            self.phase("fault")
        state = self.auto.state()
        self.assertIsNone(state["req"])
        self.assertIsNone(state["pickup_req"])
        self.assertTrue(state["pickup_busy"])
        self.assertFalse(state["pickup_done"])
        self.assertFalse(state["pickup_ok"])
        self.assertEqual(self.device.writes[-1], (drive.DI, drive.OFF))
        self.assertTrue(self.server.connection.session_connected)

    def test_auto_handshake_waits_for_control_recovery_and_new_edges_without_a_browser(self):
        self.robot_fixture()
        robot = self.server.connection.controller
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
        service = self.server.e350
        before = service.path.read_bytes()
        with WebServer(0, managed=True, e350_config=service.path) as restarted:
            restored = restarted.e350.handshake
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
        self.server.e350.maintain_handshake(self.server)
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
        wait_until(lambda: not self.auto.enabled and not self.server.e350.controller.state()["busy"])
        self.server.e350.maintain_handshake(self.server)
        self.assertFalse(self.auto.enabled)
        self.assertTrue(self.auto.state()["stopped"])
        self.assertEqual(self.device.writes, [(drive.DI, drive.OFF)])

    def test_pickup_does_not_query_agv_or_depend_on_its_session(self):
        self.robot_fixture(max_nm="1.400")
        self.model.plan_id = 15
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        self.phase("ready")
        status = agv_sample(code=0, vx=-0.002)
        status.speed["w"] = 0.001
        read = Mock(return_value=status)
        vehicle = SimpleNamespace(session_connected=True, controller=SimpleNamespace(read_status=read))
        with patch.object(self.server, "agv_connection", vehicle):
            self.model.coils[33] = True
            wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60 or read.called)
            read.assert_not_called()
            vehicle.session_connected = False
            self.server.agv_connection = SimpleNamespace(session_connected=False)
            with patch.object(self.model, "read_coils", wraps=self.model.read_coils) as polls:
                wait_until(lambda: polls.call_count >= 2, timeout=1.5)
            self.assertTrue(self.auto.state()["pickup_busy"])
            self.model.coils[33] = False
            self.phase("done")
            self.assertEqual(self.model.write_log[-3:], [(5, 101, (1,)), (5, 99, (0,)), (5, 100, (1,))])
            self.assertEqual(self.device.writes.count((drive.DI, 0x8008)), 1)
            self.phase("ready")
            self.model.coils[32] = True
            self.phase("done")
            self.assertEqual(self.model.write_log[-3:], [(5, 98, (1,)), (5, 96, (0,)), (5, 97, (1,))])
            read.assert_not_called()

    def test_pickup_ignores_pending_navigation_and_busy_agv_lock(self):
        self.robot_fixture()
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        self.phase("ready")
        with patch.object(self.server.workflow, "navigation", object()), self.server.agv_operation:
            self.model.coils[33] = True
            wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60, timeout=1.5)
            self.model.coils[33] = False
            self.phase("done")
            self.assertTrue(self.auto.state()["pickup_ok"])

    def test_pickup_stops_on_robot_plan_change_without_done(self):
        self.robot_fixture()
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        self.phase("ready")
        self.model.coils[33] = True
        wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60)
        self.model.plan_id += 1
        self.phase("fault")
        self.assertEqual(self.device.writes[-1], (drive.DI, drive.OFF))
        self.assertTrue(self.auto.state()["pickup_busy"])
        self.assertFalse(self.auto.state()["pickup_done"])
        self.assertFalse(self.auto.state()["pickup_ok"])

    def test_tightening_does_not_query_agv_or_depend_on_its_session(self):
        self.robot_fixture()
        self.gateway.running = True
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        self.phase("ready")
        status = agv_sample(code=0, vx=-0.001)
        status.speed["w"] = 0.001
        read = Mock(return_value=status)
        vehicle = SimpleNamespace(session_connected=True, controller=SimpleNamespace(read_status=read))
        with patch.object(self.server, "agv_connection", vehicle):
            self.model.coils[32] = True
            wait_until(lambda: self.device.values.get(drive.DO) == 1 or read.called)
            read.assert_not_called()
            vehicle.session_connected = False
            self.server.agv_connection = SimpleNamespace(session_connected=False)
            with patch.object(self.model, "read_coils", wraps=self.model.read_coils) as polls:
                wait_until(lambda: polls.call_count >= 2, timeout=1.5)
            self.assertTrue(self.auto.state()["busy"])
            self.device.values[drive.DO] = 2
            self.phase("done")
            self.assertTrue(self.auto.state()["ok"])
            self.assertFalse(self.auto.state()["busy"])
            self.assertEqual(self.device.writes.count((drive.DI, drive.FORWARD)), 1)
            self.model.coils[32] = False
            self.phase("ready")
            read.assert_not_called()

    def test_tightening_ignores_pending_agv_navigation(self):
        self.robot_fixture()
        self.arm()
        self.phase("ready")
        with patch.object(self.server.workflow, "navigation", object()):
            self.model.coils[32] = True
            self.phase("done")
            self.assertTrue(self.auto.state()["ok"])

    def test_pickup_needs_new_edge_after_robot_safety_rejection(self):
        self.robot_fixture()
        self.model.emergency_healthy = False
        self.arm(pickup={"speed": -60, "limit": 150, "duration_ms": 2000})
        self.phase("ready")
        self.model.coils[33] = True
        self.phase("sync")
        self.model.emergency_healthy = True
        with patch.object(self.model, "read_coils", wraps=self.model.read_coils) as polls:
            wait_until(lambda: polls.call_count >= 2, timeout=1.5)
        self.assertFalse(self.device.writes)
        self.assertFalse(self.auto.state()["pickup_busy"])
        self.model.coils[33] = False
        self.phase("ready")
        self.model.coils[33] = True
        wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60)
        self.model.coils[33] = False
        self.phase("done")
        self.assertTrue(self.auto.state()["pickup_ok"])
        self.assertEqual(self.device.writes.count((drive.DI, 0x8008)), 1)

    def test_stop_during_verification_wins_over_enable(self):
        self.robot_fixture()
        verify = self.auto.verify

        def interrupt(*args):
            verify(*args)
            self.auto.request_stop()

        with patch.object(self.auto, "verify", interrupt):
            self.arm(expected=409)
        self.server.e350.maintain_handshake(self.server)
        self.assertFalse(self.auto.enabled)
        self.assertTrue(self.auto.state()["stopped"])
        self.assertEqual(self.device.writes, [])

    def test_manual_entry_is_verified_and_preserved_for_single_start(self):
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
        device = self.gateway.device
        device.values.update({0xE169: 500, 0xE157: 400, 0xE155: 0})
        state = self.server.e350.controller.state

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
        self.assertRegex(response.getheader("X-E350-Trace"), "^[0-9a-f]{16}$")
        response.read()

    def test_manual_pickup_has_no_false_success_or_tightening_log(self):
        self.assertEqual(self.call("/e350/api/connection", self.settings())[0], 200)
        self.assertEqual(self.call("/api/tasks/pause", {})[0], 200)
        state = self.server.e350.controller.state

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
            wait_until(lambda: self.server.e350.controller.state().get("rpm") == -60)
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
        restarted = E350Service(self.server.e350.path)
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
        wait_until(lambda: self.server.e350.controller.state().get("rpm") == -50)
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
        restarted = E350Service(self.server.e350.path)
        self.addCleanup(restarted.close)
        self.assertEqual((restarted.handshake.targets["angle"], restarted.handshake.timeout_ms), (3600, 3000))
        self.assertFalse(restarted.handshake.enabled)

    def test_robot_tightening_records_each_completion_without_a_counter(self):
        self.gateway.unsupported = {drive.COUNT}
        self.gateway.increment = 0
        self.gateway.count = 0
        self.robot_fixture()
        self.arm()
        self.phase("ready")
        for index, code in enumerate((0, 0, 1, 2, 3, 4, 5, 65535), 1):
            self.gateway.result_code = code
            self.gateway.finish_do = {1: 0x10, 2: 0x20}.get(code, 2)
            self.model.coils[32] = True
            self.phase("done")
            self.assertEqual(self.model.write_log[-3:], [(5, 98, (int(code == 0),)), (5, 96, (0,)), (5, 97, (1,))])
            self.assertEqual(self.auto.state()["ok"], code == 0)
            self.model.coils[32] = False
            self.phase("ready")
            history = self.call("/e350/api/history")[1]
            self.assertEqual(history["total"], index)
            self.assertEqual(history["rows"][0]["code"], code)
        self.assertEqual(history["ok"], 2)
        self.assertEqual(history["missed"], 0)
        self.assertEqual(self.device.writes.count((drive.DI, drive.FORWARD)), 8)

    def test_assembly_torque_follows_robot_plan_and_preserves_default(self):
        self.robot_fixture(max_nm="1.600")
        self.arm(torque=500)
        self.phase("ready")
        targets = self.call("/e350/api/status")[1]["handshake"]["program_torque_nm"]
        self.assertEqual(targets, {"15": 1.4, "16": 1.6, "17": 1.6})
        for pid, target in ((15, 1400), (16, 1600), (17, 1600), (15, 1400), (2, 500)):
            self.model.plan_id = pid
            for measured in (target - 1, target):
                self.gateway.result_torque = measured
                self.model.coils[32] = True
                self.phase("done")
                self.assertEqual(self.device.values[drive.TORQUE], target)
                self.assertIs(self.auto.state()["ok"], measured >= target)
                row = self.call("/e350/api/history")[1]["rows"][0]
                self.assertEqual(row["target_torque"], target / 1000)
                self.assertEqual(row["torque"], measured / 1000)
                self.assertIs(row["ok"], measured >= target)
                self.model.coils[32] = False
                self.phase("ready")
        self.assertEqual(self.auto.targets["torque"], 500)

    def test_assembly_torque_outside_authorized_limits_never_starts(self):
        self.robot_fixture(max_nm="1.400")
        self.model.plan_id = 16
        self.arm(torque=1400)
        self.phase("ready")
        self.model.coils[32] = True
        self.phase("done")
        self.assertFalse(self.auto.state()["ok"])
        self.assertIn("扭矩", self.auto.state()["note"])
        self.assertFalse(self.device.writes)
        self.assertEqual(self.call("/e350/api/history")[1]["total"], 0)

    def test_job_progress_binds_automatic_attempts_by_task_and_screw(self):
        from mddriver import agv
        from mddriver.web import AgvConnection
        from tests import fake_amr_sdk
        from tests.seer_peer import SeerSimulator

        self.enterContext(patch.object(agv, "_flexiv_amr", fake_amr_sdk))
        vehicle = self.enterContext(SeerSimulator())
        agv_controller = agv.AgvController(agv.AgvConfig(host="127.0.0.1", **vehicle.ports))
        agv_controller.connect()
        self.addCleanup(agv_controller.disconnect)
        self.server.agv_connection = AgvConnection(44, agv_controller)
        peer = self.enterContext(FlexivSimulator(run_seconds=60, plans_without_route=(17,)))
        robot = RobotController(RobotConfig(host="127.0.0.1", port=peer.port))
        robot.connect()
        self.addCleanup(robot.disconnect)
        self.server.connection = Connection(45, robot, True)
        self.server.progress_enabled = True
        self.model = peer.model
        self.model.progress = (3, 1, 3, 5, 4, 3, 2, 3)
        settings = self.settings()
        settings["control"]["torque_max_nm"] = "1.600"
        self.assertEqual(self.call("/e350/api/connection", settings)[0], 200)
        self.auto = self.server.e350.handshake
        self.addCleanup(self.auto.close)
        self.arm(torque=500)
        self.phase("ready")
        code, receipt = self.call("/api/tasks/program-17", {"confirmed": True})
        self.assertEqual(code, 202, receipt)
        wait_until(lambda: self.model.running and self.server.progress is not None)
        for code in (10, 100, 102):
            self.model.progress = (10, 10, 10, code, 10, 10, 10, 10)
            wait_until(lambda code=code: self.server.progress.view["io"] == [code, 10])
        for screw, torque, passed in [(0, 1599, False), *((i, 1600, True) for i in range(6))]:
            self.gateway.result_torque = torque
            self.model.progress = (3, 1, 3, screw, 3, 3, 2, 3)
            self.model.coils[32] = True
            self.phase("done")
            self.assertEqual(self.auto.state()["ok"], passed)
            driver = self.call(receipt["status_url"])[1]["job_progress"]["driver"]
            self.assertEqual(driver["phase"], "done")
            self.assertEqual(driver["action"], "tighten")
            self.assertEqual(driver["latest"]["torque"], torque / 1000)
            self.assertEqual(driver["latest"]["ok"], passed)
            self.assertEqual(self.server.progress.view["passed"], list(range(1, screw + 1)))
            self.model.progress = (3, 1, 3, screw, 4, 3, 2, 3)
            self.model.coils[32] = False
            self.phase("ready")
            self.assertEqual(self.server.progress.view["passed"], list(range(1, screw + 1 + int(passed))))
        with self.model._lock:
            self.model._running_until = time.monotonic() - 1
        wait_until(lambda: not self.server.task_queue.has_active)
        view = self.call("/api/tasks")[1]["job_progress"]
        self.assertEqual(view["task_id"], receipt["task"]["id"])
        self.assertEqual(view["phase"], "completed")
        self.assertEqual(view["passed"], [1, 2, 3, 4, 5, 6])
        self.assertEqual([a["point"] for a in view["attempts"]], [1, 1, 2, 3, 4, 5, 6])
        self.assertEqual([a["torque"] for a in view["attempts"][:2]], [1.599, 1.600])
        self.assertEqual(view["attempts"][0]["result"], "扭矩不足")
        self.assertEqual(view["attempts"][1]["target"], 1.6)
        self.assertEqual({r for r in self.model.reads if r[0] == 3 and r[1] >= 220}, {(3, 238, 4)})

    def test_robot_low_torque_overrides_normal_code_for_feedback_and_history(self):
        self.robot_fixture()
        self.arm(torque=500)
        self.phase("ready")
        for torque, passed in ((500, True), (69, False), (128, False), (499, False), (501, True)):
            with self.subTest(torque=torque):
                self.gateway.result_torque = torque
                self.model.coils[32] = True
                self.phase("done")
                self.assertEqual(self.model.write_log[-3:], [(5, 98, (int(passed),)), (5, 96, (0,)), (5, 97, (1,))])
                self.assertIs(self.auto.state()["ok"], passed)
                if not passed:
                    self.assertIn("扭矩不足", self.auto.state()["note"])
                self.model.coils[32] = False
                self.phase("ready")
                history = self.call("/e350/api/history")[1]
                row = history["rows"][0]
                self.assertEqual((row["code"], row["torque"], row["target_torque"]), (0, torque / 1000, 0.5))
                self.assertIs(row["ok"], passed)
                self.assertEqual(row["result"], "正常" if passed else "扭矩不足")
        self.assertEqual((history["total"], history["ok"]), (5, 2))

    def test_robot_result_read_failure_never_reuses_last_success(self):
        self.robot_fixture()
        self.gateway.increment = 0
        self.arm()
        self.phase("ready")
        self.model.coils[32] = True
        self.phase("done")
        self.assertTrue(self.auto.state()["ok"])
        self.model.coils[32] = False
        self.phase("ready")
        self.gateway.unsupported = {0x20C8}
        self.model.coils[32] = True
        self.phase("done")
        self.assertFalse(self.auto.state()["ok"])
        self.assertIsNone(self.server.e350.controller.state()["result"])
        self.assertEqual(self.store.query("")["total"], 1)
        self.assertEqual(self.model.write_log[-3:], [(5, 98, (0,)), (5, 96, (0,)), (5, 97, (1,))])

    def test_robot_history_error_is_visible_and_does_not_change_driver_result(self):
        self.robot_fixture()
        self.gateway.increment = 0
        self.arm()
        self.phase("ready")
        with patch.object(self.store, "record_completion", side_effect=sqlite3.OperationalError("disk full")):
            self.model.coils[32] = True
            self.phase("done")
        self.assertTrue(self.auto.state()["ok"])
        self.assertIn("历史保存失败", self.auto.state()["note"])
        self.assertEqual(self.store.query("")["total"], 0)

    def test_robot_abnormal_output_cannot_pass_on_a_stale_normal_result(self):
        self.robot_fixture()
        self.gateway.increment = 0
        self.gateway.finish_do = 0x10
        self.arm()
        self.phase("ready")
        self.model.coils[32] = True
        self.phase("done")
        self.assertFalse(self.auto.state()["ok"])
        self.assertIn("冲突", self.auto.state()["note"])
        self.assertEqual(self.store.query("")["total"], 0)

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
        for increment, task, code, ok in ((0, 0, 0, True), (2, 0, 0, True), (0, 1, 0, False), (1, 0, 1, False)):
            self.model.vision_bits = set()
            self.phase("ready")
            self.gateway.increment, self.gateway.task, self.gateway.result_code = increment, task, code
            self.model.vision_bits = {32}
            self.phase("done")
            self.assertIs(self.auto.state()["ok"], ok)
            self.assertFalse(self.auto.state()["busy"])
        self.assertEqual(self.device.writes.count((drive.DI, drive.FORWARD)), 4)
        self.assertEqual([r["code"] for r in self.store.query("")["rows"]], [1, 0, 0])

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
        self.assertTrue(self.server.e350.controller.state()["uncertain"])
        self.arm(expected=409)
        self.assertEqual(self.model.write_log[-1], (5, 96, (1,)))

    def test_robot_handshake_pause_while_running_stops_and_inhibits(self):
        self.robot_fixture()
        self.gateway.running = True
        self.arm()
        self.phase("ready")
        self.model.vision_bits = {32}
        wait_until(lambda: bool(self.device.writes))
        self.assertTrue(self.server.e350.motion_blocked())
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
        self.assertTrue(self.server.e350.motion_blocked())
        self.assertEqual(self.call("/api/tasks/resume", {})[0], 409)

    def test_robot_handshake_stops_on_session_loss_and_requires_new_low(self):
        self.robot_fixture()
        self.gateway.running = True
        self.arm()
        self.phase("ready")
        self.model.vision_bits = {32}
        wait_until(lambda: bool(self.device.writes))
        with self.server.operation:
            self.server.connection.controller.disconnect()
        self.phase("fault")
        self.assertEqual(self.device.writes[-1], (drive.DI, drive.OFF))
        self.assertNotIn((5, 97, (1,)), self.model.write_log)
        self.arm(expected=409)
        self.server.connection.controller.connect()
        self.arm()
        wait_until(lambda: self.auto.state()["req"])
        self.assertEqual(self.auto.state()["phase"], "sync")
        self.assertEqual(len(self.device.writes), 2)

    def test_lan_switch_direct_torque_and_angle_readback_1400(self):
        from ipaddress import IPv4Network

        service = self.server.e350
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
            state = service.controller.state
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
        state = self.server.e350.controller.state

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
        self.server.e350.controller.worker.join(2)
        data = [json.loads(r.getMessage().removeprefix("E350 ")) for r in logs.records]
        rows = [r for r in data if r["trace"] == result["trace"]]
        for event in ("request", "accepted", "first_heartbeat", "feedback", "result", "recorded", "finished"):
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

    def test_defaults_are_prefilled_without_arming_and_saved_across_restart(self):
        info = self.call("/e350/api/status")[1]
        self.assertEqual(
            info["defaults"],
            {
                "pickup": {"speed": -200, "limit": 800, "duration_ms": 3000},
                "entry_enabled": True,
                "entry": {"speed": 200, "angle": 7200, "limit": 800},
                "torque": 1400,
                "angle": 72000,
                "speed": 600,
                "free_duration_ms": 4000,
                "bounds": {"torque_min_nm": "1.400", "torque_max_nm": "1.600", "max_rpm": 2000},
            },
        )
        self.assertIsNone(info["handshake"]["torque"])
        self.assertIsNone(info["handshake"]["pickup"])
        self.assertFalse(info["handshake"]["enabled"])
        code, info = self.call("/e350/api/connection", self.settings())
        self.assertEqual(code, 200)
        body = {
            "action": "save",
            "revision": info["revision"],
            "torque": 900,
            "speed": 480,
            "angle": 18500,
            "timeout_ms": 9000,
            "pickup": {"speed": -90, "limit": 450, "duration_ms": 2300},
            "pickup_enabled": False,
            "manual_entry": {"speed": 145, "limit": 400, "angle": 4215},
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
        service = self.server.e350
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
        code, result = self.call(
            "/e350/api/handshake", {**legacy, "revision": result["revision"], "manual_entry": None}
        )
        self.assertEqual(code, 200)
        self.assertFalse(result["defaults"]["entry_enabled"])
        self.assertEqual(result["defaults"]["entry"], body["manual_entry"])
        self.assertEqual(self.gateway.device.writes, [])

    def test_invalid_process_defaults_do_not_change_file_or_station_limits(self):
        code, info = self.call("/e350/api/connection", self.settings())
        self.assertEqual(code, 200)
        original = self.server.e350.path.read_bytes()
        body = {
            "action": "save",
            "revision": info["revision"],
            "torque": 900,
            "speed": 400,
            "angle": 18000,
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
        self.assertTrue(self.server.e350.path.read_bytes() == original)
        self.assertEqual(self.server.e350.info()["defaults"], info["defaults"])
        self.assertEqual(self.gateway.device.writes, [])

    def test_manual_page_shares_live_controls_without_starting_the_device(self):
        manual = self.call("/e350/manual")[1]
        self.assertIn("真机操作".encode(), manual)
        self.assertIn(b"e350-pause", manual)
        for page in (manual, self.call("/tasks")[1]):
            self.assertIn(b'src="/e350.js"', page)
            for field in (
                "inspect",
                "tighten",
                "loosen",
                "free",
                "halt",
                "confirmBox",
                "history",
                "auto-save",
                "prepare",
                "setup-control",
                "min",
                "max",
                "entry-on",
                "pickup-speed",
                "duration",
            ):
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
        service = self.server.e350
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
        self.gateway.increment = 0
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

    def command(self, action, code=200, **body):
        ctrl = self.server.e350.controller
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
            self.assertEqual(tomllib.loads(self.server.e350.path.read_text())[key], value)
        self.assertEqual(self.server.e350.monitor.timeout, 0.5)
        base = "/e350/api/parameters"
        groups = self.call(base)[1]["groups"]
        self.assertEqual(len(groups), 7)
        for group in groups:
            resp = self.call(base + "?group=" + group["id"] + "&task=15")[1]
            self.assertEqual(len(resp["values"]), len(group["fields"]))
        self.assertEqual(self.call(base + "?group=basic&task=16")[0], 422)
        self.assertEqual(self.call(base + "?group=unknown")[0], 400)
        self.assertEqual(self.gateway.device.writes, [])
        self.assertIsNone(self.server.e350.monitor.sock)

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

    def test_manual_torque_shortfall_uses_command_target_in_metrics_and_history(self):
        self.enable()
        self.command("inspect", task=0)
        self.gateway.result_torque = 599
        done = self.command("tighten", task=0, torque=600, speed=250)
        self.assertEqual(done["status"], "拧紧扭矩不足")
        self.assertIn("0.599", done["note"])
        self.assertIn("0.600", done["note"])
        self.assertEqual(self.call("/e350/api/metrics")[1]["task"]["result"], "扭矩不足")
        history = self.store.query("")
        self.assertEqual((history["total"], history["ok"]), (1, 0))
        self.assertEqual(history["rows"][0]["target_torque"], 0.6)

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
        service = self.server.e350
        self.assertIsNone(service.monitor.sock)
        self.assertFalse(tomllib.loads(service.path.read_text())["enabled"])
        offline = self.call(path)[1]
        code, current = self.call("/e350/api/connection", {**offline["config"], "revision": offline["revision"]})
        self.assertEqual(code, 200)
        self.assertTrue(current["live"])
        self.assertFalse(current["control"]["ready"])
        self.assertEqual(set(self.gateway.functions), {3})
