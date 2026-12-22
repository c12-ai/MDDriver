import json
import unittest
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from mddriver.agv import (
    AgvConfig,
    AgvController,
    AgvRejected,
    load_agv_config,
    parse_agv_connection,
    sdk_available,
)
from mddriver.web import WebServer
from tests.seer_peer import SeerSimulator


class AgvConfigTests(unittest.TestCase):
    def test_load_example_toml(self):
        example = Path(__file__).resolve().parents[1] / "agv.example.toml"
        config = load_agv_config(example)
        self.assertEqual(config.host, "192.168.0.145")
        self.assertEqual(AgvConfig().host, config.host)
        self.assertEqual(config.status_port, 19204)
        self.assertEqual(config.navigation_port, 19206)
        self.assertEqual(config.stations, ("LM1", "LM2", "AP1"))

    def test_validation_rejects_bad_host_ports_and_unknown_keys(self):
        with self.assertRaises(ValueError):
            parse_agv_connection({"host": "999.1.1.1"})
        with self.assertRaises(ValueError):
            parse_agv_connection({"host": "192.168.192.5", "status_port": 0})
        with self.assertRaises(ValueError):
            parse_agv_connection({"host": "192.168.192.5", "connect_timeout_ms": 50})
        with self.assertRaises(ValueError):
            parse_agv_connection({"host": "192.168.192.5", "stations": ["LM1", ""]})

        with TemporaryDirectory() as directory:
            path = Path(directory) / "bad.toml"
            path.write_text('host = "192.168.192.5"\nunknown_key = 1\n')
            with self.assertRaises(ValueError):
                load_agv_config(path)

    def test_station_list_deduplicates_and_strips(self):
        cfg = parse_agv_connection({"host": "192.168.192.5", "stations": [" LM1 ", "LM2", "LM1"]})
        self.assertEqual(cfg.stations, ("LM1", "LM2"))


@unittest.skipUnless(sdk_available(), "flexiv_amr SDK wheel is not installed in this interpreter")
class AgvControllerTests(unittest.TestCase):
    def test_connect_reads_position_battery_and_vehicle_status(self):
        with SeerSimulator() as sim:
            sim.model.x = 3.5
            sim.model.y = 4.25
            sim.model.angle = 0.0
            sim.model.battery_level = 0.785
            sim.model.voltage = 52.1
            sim.model.current = 1.8
            sim.model.charging = True
            sim.model.auto_charge = True
            sim.model.current_station = "AP1"

            controller = AgvController(AgvConfig(host="127.0.0.1", **sim.ports))
            try:
                status = controller.connect()
                self.assertTrue(controller.session_open)
                self.assertEqual(status.info["amr_id"], "AMR-TEST-01")
                self.assertEqual(status.info["amr_name"], "TestAGV-01")
                self.assertEqual(status.info["current_map"], "lab_map_v1")
                self.assertAlmostEqual(status.pose["x"], 3.5)
                self.assertAlmostEqual(status.pose["y"], 4.25)
                self.assertEqual(status.pose["current_station"], "AP1")
                self.assertAlmostEqual(status.battery["battery_percent"], 78.5)
                self.assertAlmostEqual(status.battery["voltage"], 52.1)
                self.assertTrue(status.battery["charging"])
                self.assertTrue(status.battery["auto_charge"])
                self.assertFalse(status.emergency["active"])
                self.assertFalse(status.block["blocked"])
                self.assertEqual(status.location_status, 1)
            finally:
                controller.disconnect()
            self.assertFalse(controller.session_open)

    def test_single_and_multi_station_navigation_and_controls(self):
        with SeerSimulator() as sim:
            sim.model.current_station = "LM1"
            sim.model.blocked = True
            sim.model.block_reason = 1
            sim.model.block_id = 0
            controller = AgvController(AgvConfig(host="127.0.0.1", **sim.ports))
            try:
                controller.connect()

                # Single station -> API 3051, auto source from current_station
                res = controller.navigate(["LM2"], max_speed=0.8, method="forward")
                self.assertTrue(res["ok"])
                self.assertEqual(res["mode"], "fixed_path")
                self.assertEqual(res["source_id"], "LM1")
                self.assertEqual(res["target_ids"], ["LM2"])
                self.assertTrue(any("激光雷达" in w for w in res["warnings"]))
                self.assertEqual(res["status"]["navigation"]["task_status"], 2)
                self.assertEqual(res["status"]["navigation"]["target_id"], "LM2")
                msg_type, body = sim.model.commands[-1]
                self.assertEqual(msg_type, 3051)
                self.assertEqual(body["source_id"], "LM1")
                self.assertEqual(body["id"], "LM2")
                self.assertAlmostEqual(body["max_speed"], 0.8)
                self.assertEqual(body["method"], "forward")

                # Pause -> Resume -> Cancel -> Clear errors
                paused = controller.control_navigation("pause")
                self.assertEqual(paused["status"]["navigation"]["task_status"], 3)
                resumed = controller.control_navigation("resume")
                self.assertEqual(resumed["status"]["navigation"]["task_status"], 2)
                canceled = controller.control_navigation("cancel")
                self.assertEqual(canceled["status"]["navigation"]["task_status"], 6)
                cleared = controller.control_navigation("clear_errors")
                self.assertTrue(cleared["ok"])

                # Multi-station -> API 3066 with fallback SELF_POSITION when current_station empty
                sim.model.current_station = ""
                multi = controller.navigate(["LM2", "LM3"])
                self.assertEqual(multi["mode"], "specified_path")
                self.assertEqual(multi["source_id"], "SELF_POSITION")
                msg_type, body = sim.model.commands[-1]
                self.assertEqual(msg_type, 3066)
                segments = body["move_task_list"]
                self.assertEqual(len(segments), 2)
                self.assertEqual((segments[0]["source_id"], segments[0]["id"]), ("SELF_POSITION", "LM2"))
                self.assertEqual((segments[1]["source_id"], segments[1]["id"]), ("LM2", "LM3"))
            finally:
                controller.disconnect()

    def test_emergency_stop_blocks_navigation_without_sending_command(self):
        for field in ("emergency", "driver_emc", "soft_emc"):
            with self.subTest(field=field), SeerSimulator() as sim:
                setattr(sim.model, field, True)
                controller = AgvController(AgvConfig(host="127.0.0.1", **sim.ports))
                try:
                    controller.connect()
                    with self.assertRaises(AgvRejected):
                        controller.navigate(["LM2"])
                    self.assertEqual(sim.model.commands, [])
                finally:
                    controller.disconnect()

    def test_controller_rejection_raises_agv_rejected(self):
        with SeerSimulator() as sim:
            sim.model.reject_navigation = True
            controller = AgvController(AgvConfig(host="127.0.0.1", **sim.ports))
            try:
                controller.connect()
                with self.assertRaises(AgvRejected):
                    controller.navigate(["NO_SUCH_STATION"])
            finally:
                controller.disconnect()


@unittest.skipUnless(sdk_available(), "flexiv_amr SDK wheel is not installed in this interpreter")
class AgvWebTests(unittest.TestCase):
    def setUp(self):
        self.sim = self.enterContext(SeerSimulator())
        self.server = self.enterContext(WebServer(0, can_configure=True, can_configure_agv=True))
        worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def request(self, path, payload=None, *, origin=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if payload is None:
                conn.request("GET", path)
            else:
                conn.request(
                    "POST",
                    path,
                    body=json.dumps(payload),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": origin or self.origin,
                    },
                )
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def agv_settings(self, connection_id):
        return {
            "host": "127.0.0.1",
            **self.sim.ports,
            "stations": ["LM1", "LM2", "AP1"],
            "connection_id": connection_id,
        }

    def test_agv_full_web_lifecycle_and_polling(self):
        clock = self.enterContext(patch("mddriver.web.monotonic", return_value=200.0))
        code, initial = self.request("/api/agv/config")
        self.assertEqual(code, 200, initial)
        self.assertEqual(initial["mode"], "disconnected")
        self.assertTrue(initial["sdk_available"])
        self.assertFalse(initial["session_connected"])

        # Disconnected requests rejected cleanly
        code, err = self.request("/api/agv/status")
        self.assertEqual(code, 409, err)
        code, err = self.request(
            "/api/agv/navigate",
            {"connection_id": initial["connection_id"], "confirmed": True, "target_ids": ["LM2"]},
        )
        self.assertEqual(code, 409, err)

        # Bad origin rejected
        code, err = self.request(
            "/api/agv/connection",
            self.agv_settings(initial["connection_id"]),
            origin="https://evil.example",
        )
        self.assertEqual(code, 403, err)

        # Connect
        code, connected = self.request("/api/agv/connection", self.agv_settings(initial["connection_id"]))
        self.assertEqual(code, 200, connected)
        self.assertTrue(connected["config"]["session_connected"])
        self.assertEqual(connected["config"]["stations"], ["LM1", "LM2", "AP1"])
        self.assertAlmostEqual(connected["status"]["battery"]["battery_percent"], 84.0)
        self.assertEqual(connected["status"]["pose"]["current_station"], "LM1")
        rev = connected["config"]["connection_id"]
        reads_after_connect = len(self.sim.model.status_reads)

        # Poll within 1 second shares cached sample
        clock.return_value = 200.5
        code, cached = self.request(f"/api/agv/status?poll=1&connection_id={rev}")
        self.assertEqual(code, 200, cached)
        self.assertEqual(cached["sampled_at"], connected["sampled_at"])
        self.assertEqual(len(self.sim.model.status_reads), reads_after_connect)

        # Poll after 1 second reads fresh battery & pose
        self.sim.model.battery_level = 0.72
        self.sim.model.x = 5.0
        clock.return_value = 201.1
        code, fresh = self.request(f"/api/agv/status?poll=1&connection_id={rev}")
        self.assertEqual(code, 200, fresh)
        self.assertAlmostEqual(fresh["status"]["battery"]["battery_percent"], 72.0)
        self.assertAlmostEqual(fresh["status"]["pose"]["x"], 5.0)
        self.assertGreater(len(self.sim.model.status_reads), reads_after_connect)

        # Unconfirmed navigate rejected
        code, unconfirmed = self.request(
            "/api/agv/navigate",
            {"connection_id": rev, "confirmed": False, "target_ids": ["LM2"]},
        )
        self.assertEqual(code, 400, unconfirmed)

        # Confirmed navigate succeeds
        code, nav = self.request(
            "/api/agv/navigate",
            {"connection_id": rev, "confirmed": True, "target_ids": ["LM2"], "source_id": "LM1"},
        )
        self.assertEqual(code, 200, nav)
        self.assertEqual(nav["outcome"], "dispatched")
        self.assertEqual(nav["mode"], "fixed_path")
        self.assertEqual(nav["status"]["navigation"]["target_id"], "LM2")

        # Pause & cancel via /api/agv/control
        code, paused = self.request("/api/agv/control", {"connection_id": rev, "action": "pause"})
        self.assertEqual(code, 200, paused)
        self.assertEqual(paused["status"]["navigation"]["task_status"], 3)

        code, canceled = self.request("/api/agv/control", {"connection_id": rev, "action": "cancel"})
        self.assertEqual(code, 200, canceled)
        self.assertEqual(canceled["status"]["navigation"]["task_status"], 6)

        # Disconnect invalidates old revision
        code, disconnected = self.request("/api/agv/disconnect", {"connection_id": rev})
        self.assertEqual(code, 200, disconnected)
        self.assertFalse(disconnected["config"]["session_connected"])
        self.assertNotEqual(disconnected["config"]["connection_id"], rev)

        code, stale = self.request(f"/api/agv/status?poll=1&connection_id={rev}")
        self.assertEqual(code, 409, stale)

        # Robot Modbus config remains completely untouched
        code, robot_cfg = self.request("/api/config")
        self.assertEqual(code, 200, robot_cfg)
        self.assertEqual(robot_cfg["mode"], "disconnected")

    def test_pinned_agv_config_connects_on_manual_refresh(self):
        cfg = AgvConfig(host="127.0.0.1", stations=("LM1", "LM2"), **self.sim.ports)
        pinned = self.enterContext(
            WebServer(0, agv_controller=AgvController(cfg), can_configure_agv=False)
        )
        worker = Thread(target=pinned.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(pinned.shutdown)

        def req(path, payload=None):
            conn = HTTPConnection("127.0.0.1", pinned.server_port, timeout=5)
            try:
                if payload is None:
                    conn.request("GET", path)
                else:
                    conn.request(
                        "POST",
                        path,
                        body=json.dumps(payload),
                        headers={
                            "Content-Type": "application/json",
                            "Origin": f"http://127.0.0.1:{pinned.server_port}",
                        },
                    )
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        code, initial = req("/api/agv/config")
        self.assertEqual(code, 200, initial)
        self.assertFalse(initial["can_configure"])
        self.assertFalse(initial["session_connected"])

        # Reconfiguration blocked in pinned mode
        code, blocked = req(
            "/api/agv/connection",
            {"host": "127.0.0.1", **self.sim.ports, "connection_id": initial["connection_id"]},
        )
        self.assertEqual(code, 409, blocked)

        # Manual refresh establishes session
        code, status = req("/api/agv/status")
        self.assertEqual(code, 200, status)
        self.assertTrue(status["session_connected"])
        self.assertAlmostEqual(status["status"]["pose"]["x"], 2.35)

    def test_agv_live_settings_updates_stations_without_reconnecting_tcp(self):
        code, initial = self.request("/api/agv/config")
        self.assertEqual(code, 200, initial)
        # Connect with IP + ports only
        code, connected = self.request(
            "/api/agv/connection",
            {"host": "127.0.0.1", **self.sim.ports, "connection_id": initial["connection_id"]},
        )
        self.assertEqual(code, 200, connected)
        rev = connected["config"]["connection_id"]
        controller = self.server.agv_connection.controller
        assert controller is not None
        client = controller._client

        # Reject IP or port edits via /api/agv/settings
        code, bad_host = self.request(
            "/api/agv/settings",
            {"host": "127.0.0.2", "connection_id": rev},
        )
        self.assertEqual(code, 400, bad_host)
        code, bad_port = self.request(
            "/api/agv/settings",
            {"status_port": self.sim.ports["status_port"] + 1, "connection_id": rev},
        )
        self.assertEqual(code, 400, bad_port)

        # Update preset stations live without touching TCP client
        code, updated = self.request(
            "/api/agv/settings",
            {"stations": ["LM10", "LM20", "AP5"], "connection_id": rev},
        )
        self.assertEqual(code, 200, updated)
        self.assertEqual(updated["config"]["stations"], ["LM10", "LM20", "AP5"])
        current = self.server.agv_connection.controller
        self.assertIs(current, controller)
        assert current is not None
        self.assertIs(current._client, client)
        self.assertTrue(updated["config"]["session_connected"])
