"""No hardware, no network. Inject lost echoes and stale measurements."""

import json
import socket
import struct
import threading
import unittest
from unittest.mock import patch

from mddriver.e350 import drive, events, telemetry
from tests import required


class Device:
    unit = 1

    def __init__(self):
        self.values = {
            0x2002: 1,
            0x2098: 0x8000,
            0xE12C: 500,
            0xE15E: 200,
            0xE135: 1000,
            0xE130: 1,
            0xE13A: 3600,
            0xE154: 300,
            0xE157: 500,
            0xE17C: -180,
            0xE17D: 3600,
            0xE17F: 800,
        }
        self.writes = []
        self.started = threading.Event()
        self.lost = None
        self.ignore = None

    def close(self):
        pass

    def value(self, reg, count=1, signed=False):
        return self.values.get(reg, 0)

    def write(self, reg, value):
        self.writes.append((reg, value))
        if self.ignore != reg:
            self.values[reg] = value
        if reg == drive.DI:
            self.values[drive.DO] = int(value != drive.OFF)
            if value != drive.OFF:
                self.started.set()
        if self.lost == value:
            raise TimeoutError()


class DriveTests(unittest.TestCase):
    def setUp(self):
        self.link = Device()
        self.limits = drive.policy("1", "0.100", "1.000", "500", "/dev/ttyUSB0", "127.0.0.1")
        self.binding = 1
        self.controller = drive.Controller(self.limits, threading.Lock(), lambda op: (self.link, None, self.binding))
        self.assertTrue(self.execute("inspect")["ready"])
        self.addCleanup(self.controller.shutdown)

    def submit(self, action, **kwargs):
        if action != "stop":
            kwargs["revision"] = self.controller.state()["revision"]
        self.controller.submit(dict(action=action, **kwargs))

    def done(self):
        required(self.controller.worker).join(3)
        self.assertFalse(self.controller.state()["busy"])
        return self.controller.state()

    def execute(self, action, **kwargs):
        self.submit(action, **kwargs)
        if action in ("switch", "tighten", "loosen"):
            self.submit("pulse")
        return self.done()

    def test_bounds_and_field_allowlist(self):
        for data in (
            {"torque": 99, "speed": 20},
            {"torque": 1001, "speed": 20},
            {"torque": 500, "speed": 501},
            {"torque": 500, "speed": True},
            {"torque": 300, "speed": 100, "unit": 2},
        ):
            with self.assertRaises(ValueError):
                self.submit("tighten", **data)
        for allow in ("private", "192.168.1.0/24"):
            with self.assertRaises(ValueError):
                drive.policy("1", "0.100", "1", "500", "/dev/ttyUSB0", allow)
        self.assertFalse(self.link.writes)

    def test_interlocks_before_writing(self):
        for reg, value in (
            (drive.FAULT, 1),
            (drive.RPM, 120),
            (drive.DO, 1),
            (drive.DI, 0x8002),
            (drive.MODE, 0),
            (0xE130, 0),
            (0xE135, 0),
            (0xE154, 700),
        ):
            with self.subTest(reg=reg), patch.dict(self.link.values, {reg: value}):
                self.assertEqual(self.execute("tighten", torque=600, speed=300)["status"], "未启动")
            self.execute("inspect")
        self.assertEqual(self.link.writes, [])
        self.binding = 2
        self.execute("loosen")
        self.assertFalse(self.link.writes)

    def test_advanced_limits_prevent_start_and_physical_inputs_block_switch(self):
        for register, value in ((0xE157, 0), (0xE160, 1001), (0xE169, 1001), (0xE16A, 1001), (0xE01A, 1)):
            with self.subTest(register=register), patch.dict(self.link.values, {register: value}):
                self.assertEqual(self.execute("tighten", torque=500, speed=200)["status"], "未启动")
            self.execute("inspect")
        self.link.values[0x20F1] = 8
        self.submit("switch_io", confirm="IO")
        self.submit("pulse")
        self.assertEqual(self.done()["status"], "未启动")
        self.assertEqual(self.link.writes, [])

    def test_readback_mismatch(self):
        self.link.ignore = drive.TORQUE
        data = self.execute("tighten", torque=600, speed=200)
        self.assertEqual(self.link.writes, [(drive.TORQUE, 600)])
        self.assertIn("读回", data["note"])

    def test_start_timeout_drops_request_once(self):
        self.link.lost = drive.FORWARD
        data = self.execute("tighten", torque=500, speed=200)
        self.assertEqual(self.link.writes, [(drive.DI, drive.FORWARD), (drive.DI, drive.OFF)])
        self.assertIsNone(data["result"])
        self.assertFalse(data["uncertain"])

    def test_stop_timeout_locks_out_new_motion(self):
        self.link.lost = drive.OFF
        self.assertTrue(self.execute("stop")["uncertain"])
        self.assertFalse(self.execute("inspect")["ready"])
        with self.assertRaises(ValueError):
            self.submit("loosen")
        self.link.lost = None
        self.assertFalse(self.execute("stop")["uncertain"])

    def test_heartbeat_loss_and_replay(self):
        rev = self.controller.revision
        with patch.object(drive, "LEASE", 0.15):
            self.submit("loosen")
            self.submit("pulse")
            self.assertTrue(self.link.started.wait(1))
            with self.assertRaises(ValueError):
                self.submit("loosen")
            with self.assertRaises(ValueError):
                self.controller.submit({"action": "loosen", "revision": rev})
            self.assertIn("心跳", self.done()["note"])
        self.assertEqual(self.link.writes, [(drive.DI, drive.REVERSE), (drive.DI, drive.OFF)])

    def test_slow_start_echo_stops_without_extending_manual_duration(self):
        self.execute("inspect", current=True)
        original = self.link.write

        def delayed(reg, value):
            original(reg, value)
            if reg == drive.DI and value == 0x8008:
                threading.Event().wait(0.51)

        self.link.write = delayed
        self.submit("pickup", current=True, speed=80, limit=100, duration_ms=500)
        self.submit("pulse")
        state = self.done()
        self.assertIn("未能采样转速", state["note"])
        self.assertGreaterEqual(state["start_ack_ms"], 500)
        self.assertFalse(state["pickup_ok"])
        self.assertFalse(state["uncertain"])
        self.assertEqual(self.link.writes[-2:], [(drive.DI, 0x8008), (drive.DI, drive.OFF)])

    def test_no_write_before_first_heartbeat(self):
        with patch.object(drive, "LEASE", 0.08):
            self.submit("tighten", torque=600, speed=300)
            self.done()
        self.assertFalse(self.link.writes)

    def test_stale_arrival_bit_is_not_a_result(self):
        self.link.values[drive.DO] = 2
        with (
            patch.object(self.link, "write", side_effect=lambda reg, value: self.link.writes.append((reg, value))),
            patch.object(drive, "LEASE", 0.15),
        ):
            data = self.execute("tighten", torque=500, speed=200)
            self.assertIn("心跳", data["note"])
            self.assertIsNone(data["result"])

    def test_verified_completion_commits_once_even_before_next_poll(self):
        import tempfile
        from pathlib import Path

        from mddriver.e350.history import Store

        store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())) / "live.sqlite3")
        self.controller.prepare = lambda op: (self.link, store, self.binding)

        def complete(*args):
            self.link.values[drive.COUNT] = 1
            return "finished"

        with (
            patch.object(self.link, "read", return_value=struct.pack(">HHIHH", 0, 501, 140, 707, 0), create=True),
            patch.object(self.controller, "watch", side_effect=complete),
        ):
            data = self.execute("tighten", torque=500, speed=200)
        self.assertEqual(data["result"]["torque"], 0.501)
        store.commit(self.limits["device"], 1, 1, 1)
        self.assertEqual(store.query("")["total"], 1)

    def test_log_modbus_exception_without_retry_or_ack(self):
        link = drive.Link(None, 1, 1)
        a, b = socket.socketpair()
        with a, b, self.assertLogs(events.LOG, level="INFO") as logs:
            link.sock = a
            b.sendall(bytes.fromhex("0001 0000 0003 01 86 02"))
            with self.assertRaises(OSError):
                link.write(drive.DI, drive.FORWARD)
            self.assertEqual(b.recv(24), bytes.fromhex("000100000006010620988001"))
        rows = [json.loads(r.getMessage().removeprefix("E350 ")) for r in logs.records]
        self.assertEqual([r["event"] for r in rows], ["write_sent", "write_error"])
        self.assertEqual(rows[-1]["modbus_exception"], 2)

    def test_invalid_echo(self):
        link = drive.Link(None, 1, 1)
        a, b = socket.socketpair()
        with a, b:
            link.sock = a
            b.sendall(bytes.fromhex("000100000006010620988002"))
            with self.assertRaises(OSError):
                link.write(drive.DI, drive.FORWARD)
            self.assertEqual(b.recv(12), bytes.fromhex("000100000006010620988001"))


class MonitorTests(unittest.TestCase):
    def test_vendor_limits_and_atomic_fields(self):
        link = drive.Link(None, 1, 1)
        for address in telemetry.DOUBLE_WORDS:
            for part in (address, address + 1):
                with self.assertRaises(ValueError):
                    telemetry.holding(None, 1, 1, part, 1)
                with self.assertRaises(ValueError):
                    link.write(part, 5)
            telemetry.check_span(address, 2)
        for count in (0, 17):
            with self.assertRaises(ValueError):
                telemetry.holding(None, 1, 1, 0x20C8, count)
        telemetry.check_span(0x20C0, 16)
        for key in ("torque", "speed", "angle", "duration", "first_speed"):
            with self.assertRaises(ValueError):
                drive.parameters.validate(
                    {
                        "group": "steps" if key == "first_speed" else "basic",
                        "task": 0,
                        "confirmed": True,
                        "before": {key: 1},
                        "values": {key: 0},
                    },
                    None,
                )

    def test_read_only_framing(self):
        a, b = socket.socketpair()
        with a, b:
            b.sendall(bytes.fromhex("0012 0000 0005 03 03 02 0258"))
            self.assertEqual(telemetry.holding(a, 18, 3, 0x20C9, 1), bytes.fromhex("0258"))
            self.assertEqual(b.recv(12), bytes.fromhex("0012 0000 0006 03 03 20C9 0001"))
            b.sendall(bytes.fromhex("0013 0000 0003 03 83 0B"))
            with self.assertRaisesRegex(telemetry.ExceptionResponse, "未响应"):
                telemetry.holding(a, 19, 3, 0x20C9, 1)
            b.sendall(bytes.fromhex("0014 0000 0005 02 03 02 0001"))
            with self.assertRaises(OSError):
                telemetry.holding(a, 20, 3, 0x20C9, 1)

    @patch.object(telemetry.socket, "create_connection")
    @patch.object(telemetry, "holding")
    def test_units_scaling_cache_and_disconnect(self, read, _):
        monitor = telemetry.Monitor()
        payload = struct.pack(">HHIHH", 8, 600, 65537, 712, 2)
        read.side_effect = [
            payload,
            struct.pack(">h", -120),
            b"\x00\x03",
            b"\x00\x10",
            b"\x00\x81",
            b"\x80\x00",
            struct.pack(">I", 66000),
            b"\x00\x01",
            OSError(),
        ]
        first = monitor.sample(("127.0.0.1", 502), 1, 1)
        self.assertEqual(
            first["task"], {"number": 8, "torque": 0.6, "angle": 6553.7, "elapsed": 712, "result": "滑牙", "code": 2}
        )
        self.assertEqual((first["rpm"], first["outputs"], first["fault"]), (-120, 3, 16))
        self.assertEqual((first["inputs"], first["aux"], first["count"], first["mode"]), (129, 32768, 66000, 1))
        self.assertEqual(monitor.sample(("127.0.0.1", 502), 1, 1), first)
        self.assertEqual(
            [c.args[3:] for c in read.call_args_list],
            [(0x20C8, 6), (0x20E6, 1), (0x20F2, 1), (0x20F4, 1), (0x20F1, 1), (0x2098, 1), (0x20D7, 2), (0x2002, 1)],
        )
        no_reply = monitor.sample(("127.0.0.1", 502), 1, 2)
        self.assertNotIn("task", no_reply)
        self.assertTrue(no_reply["errors"])
