import json
import socket
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import asdict
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from mddriver.config import Inputs, Outputs, RobotConfig, load_robot_config, parse_robot_connection
from mddriver.modbus import ModbusClient, ModbusError, ModbusResponseError
from mddriver.web import WebServer
from tests.modbus_peer import FlexivSimulator


class InputIntegerBaseTests(unittest.TestCase):
    def test_toml_example_uses_fixed_v2_int_base(self):
        example = Path(__file__).resolve().parents[1] / "robot.example.toml"
        config = load_robot_config(example)
        self.assertEqual(config.host, "192.168.0.144")
        self.assertEqual(RobotConfig().host, config.host)
        self.assertTrue(config.exclusive_control_word)
        self.assertTrue(RobotConfig().exclusive_control_word)
        self.assertEqual((config.input_int_base, config.route_address), (20, 26))
        original = example.read_text()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "robot.toml"
            path.write_text("input_int_base = 20\n" + original)
            config = load_robot_config(path)
            self.assertEqual((config.input_int_base, config.route_address), (20, 26))
            path.write_text("input_int_base = 24\n" + original)
            with self.assertRaises(ValueError):
                load_robot_config(path)

    def test_station_ownership_survives_reload_and_reconnect_but_not_rebinding(self):
        example = Path(__file__).resolve().parents[1] / "robot.example.toml"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "robot.toml"
            path.write_text(example.read_text().replace("exclusive_control_word = true", ""))
            station = load_robot_config(path)
            self.assertTrue(station.exclusive_control_word)
            self.assertTrue(parse_robot_connection({"host": station.host}, station).exclusive_control_word)
            for changes in ({"host": "127.0.0.1"}, {"port": 503}, {"unit_id": 2},
                            {"inputs": {**asdict(station.inputs), "start": 16}}):
                with self.subTest(changes=changes):
                    actual = parse_robot_connection({"host": station.host, **changes}, station)
                    self.assertFalse(actual.exclusive_control_word)
            path.write_text(example.read_text().replace("exclusive_control_word = true", "exclusive_control_word = false"))
            disabled = load_robot_config(path)
            self.assertFalse(parse_robot_connection({"host": disabled.host}, disabled).exclusive_control_word)

    def test_last_route_index_maps_to_int_in_15(self):
        config = parse_robot_connection(
            {"host": "127.0.0.1", "port": 502, "unit_id": 1, "plan_id": 1, "route_index": 15}
        )
        self.assertEqual((config.input_int_base, config.route_address), (20, 50))


class ManagedBindingTests(unittest.TestCase):
    def test_wildcard_uses_the_socket_address_for_host_and_origin_checks(self):
        server = self.enterContext(WebServer(0, managed=True, listen="0.0.0.0"))
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        address = f"127.0.0.1:{server.server_port}"
        self.assertEqual(server.server_address[0], "0.0.0.0")
        for method, host, origin, expected in (
            ("GET", address, None, 200),
            ("GET", f"localhost:{server.server_port}", None, 200),
            ("GET", f"0.0.0.0:{server.server_port}", None, 403),
            ("GET", "foreign.test", None, 403),
            ("POST", address, f"http://{address}", 409),
            ("POST", address, None, 409),
            ("POST", address, "http://foreign.test", 403),
        ):
            with self.subTest(method=method, host=host, origin=origin):
                request = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                headers = {"Host": host}
                if origin is not None:
                    headers["Origin"] = origin
                try:
                    if method == "POST":
                        headers["Content-Type"] = "application/json"
                        request.request(method, "/api/programs/start", "{}", headers)
                    else:
                        request.request(method, "/api/health", headers=headers)
                    response = request.getresponse()
                    self.assertEqual(response.status, expected)
                finally:
                    request.close()

    def test_wildcard_requires_managed_mode(self):
        with self.assertRaisesRegex(ValueError, "全部接口监听须启用流程 API"):
            WebServer(0, listen="0.0.0.0")


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("mddriver.modbus.sleep"))
        self.robot = self.enterContext(FlexivSimulator(route_index=4, run_seconds=30))
        self.server = self.enterContext(WebServer(0, can_configure=True))
        worker = Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def request(self, path, payload=None, *, origin=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if payload is None:
                connection.request("GET", path)
            else:
                connection.request(
                    "POST",
                    path,
                    body=json.dumps(payload),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": origin or self.origin,
                    },
                )
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def configuration(self):
        code, configuration = self.request("/api/config")
        self.assertEqual(code, 200, configuration)
        return configuration

    def robot_settings(self, connection_id):
        return {
            "host": "127.0.0.1",
            "port": self.robot.port,
            "unit_id": 1,
            "plan_id": 11,
            "route_index": 4,
            "connection_id": connection_id,
            "exclusive_control_word": True,
        }

    def poll(self, connection_id, *, plan=False):
        return self.request(f"/api/status?poll=1&include_plan_id={int(plan)}&connection_id={connection_id}")

    def test_poll_shares_one_sample_per_second_and_manual_refresh_reads_immediately(self):
        clock = self.enterContext(patch("mddriver.web.monotonic", return_value=100))
        self.robot.model.plan_id = 37
        initial = self.configuration()
        self.assertTrue(initial["supports_status_poll"])
        settings = self.robot_settings(initial["connection_id"]) | {"include_plan_id": False}
        code, connected = self.request("/api/connection", settings)
        self.assertEqual(code, 200, connected)
        revision = connected["config"]["connection_id"]
        self.assertEqual(self.robot.model.reads, [(3, 202, 18)])

        # A second tab cannot demand an extra transaction by requesting a richer snapshot.
        clock.return_value = 100.99
        code, with_id = self.poll(revision, plan=True)
        self.assertEqual(code, 200, with_id)
        self.assertEqual(with_id["status"]["plan_id"], 37)
        self.assertEqual(with_id["sampled_at"], connected["sampled_at"])
        self.assertEqual(self.robot.model.reads, [(3, 202, 18)])

        clock.return_value = 101.01
        code, full = self.poll(revision, plan=True)
        self.assertEqual(code, 200, full)
        self.assertEqual(full["status"]["plan_id"], 37)
        self.assertTrue(full["status"]["safety_ok"])
        self.assertGreater(full["sampled_at"], 1_000_000_000)
        self.robot.model.emergency_healthy = False
        reads = list(self.robot.model.reads)
        self.assertEqual(reads, [(3, 202, 18)] * 2)
        clock.return_value = 101.99
        for include_id in (False, True):
            code, reused = self.poll(revision, plan=include_id)
            self.assertEqual(code, 200, reused)
            self.assertEqual(reused["connection_id"], revision)
            self.assertTrue(reused["session_connected"])
            if not reused.get("skipped"):
                self.assertEqual(reused["sampled_at"], full["sampled_at"])
                self.assertTrue(reused["status"]["safety_ok"])
                self.assertEqual(reused["status"]["plan_id"], 37 if include_id else None)
                self.assertEqual("218" in reused["status"]["registers"], include_id)
                self.assertEqual("219" in reused["status"]["registers"], include_id)
            self.assertEqual(self.robot.model.reads, reads)

        code, manual = self.request("/api/status?include_plan_id=0")
        self.assertEqual(code, 200, manual)
        self.assertFalse(manual["status"]["safety_ok"])
        self.assertEqual(self.robot.model.reads, [*reads, (3, 202, 18)])
        self.assertEqual(self.robot.model.write_log, [])

    def test_poll_skips_busy_controller_and_honors_communication_error_backoff(self):
        clock = self.enterContext(patch("mddriver.web.monotonic", return_value=100))
        settings = self.robot_settings(self.configuration()["connection_id"]) | {"include_plan_id": False}
        code, connected = self.request("/api/connection", settings)
        self.assertEqual(code, 200, connected)
        revision = connected["config"]["connection_id"]
        clock.return_value = 102
        with self.server.operation:
            code, busy = self.poll(revision)
            self.assertEqual(code, 200, busy)
            self.assertTrue(busy["ok"] and busy["skipped"] and busy["session_connected"])
            self.assertEqual(busy["connection_id"], revision)
            self.assertNotIn("status", busy)
        self.assertEqual(self.robot.model.reads, [(3, 202, 18)])

        with patch.object(ModbusClient, "read_holding", side_effect=ModbusResponseError("busy")) as rejected:
            code, failed = self.poll(revision)
            self.assertEqual(code, 502, failed)
            self.assertTrue(failed["session_connected"])
            clock.return_value = 102.99
            code, cached_error = self.poll(revision)
            self.assertEqual(code, 502, cached_error)
            self.assertFalse(cached_error["ok"])
            self.assertEqual(cached_error["message"], failed["message"])
            self.assertNotIn("status", cached_error)
            rejected.assert_called_once()
        clock.return_value = 104
        code, recovered = self.poll(revision)
        self.assertEqual(code, 200, recovered)
        self.assertTrue(recovered["status"]["safety_ok"])
        self.assertEqual(self.robot.model.reads, [(3, 202, 18)] * 2)
        self.assertEqual(self.robot.model.write_log, [])

    def test_disconnect_waits_for_current_poll_and_other_tabs_cannot_start_another_read(self):
        clock = self.enterContext(patch("mddriver.web.monotonic", return_value=100))
        settings = self.robot_settings(self.configuration()["connection_id"]) | {"include_plan_id": False}
        code, connected = self.request("/api/connection", settings)
        self.assertEqual(code, 200, connected)
        revision = connected["config"]["connection_id"]
        clock.return_value = 102
        in_read = Event()
        release = Event()
        read_holding = ModbusClient.read_holding

        def slow_read(client, address, count):
            in_read.set()
            if not release.wait(timeout=3):
                raise TimeoutError("test did not release the read")
            return read_holding(client, address, count)

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(ModbusClient, "read_holding", slow_read):
            current = pool.submit(self.poll, revision)
            try:
                self.assertTrue(in_read.wait(timeout=2))
                disconnect = pool.submit(self.request, "/api/disconnect", {"connection_id": revision})
                with self.assertRaises(FutureTimeoutError):
                    disconnect.result(timeout=0.1)
                code, skipped = self.poll(revision)
                self.assertEqual(code, 200, skipped)
                self.assertTrue(skipped["skipped"])
                self.assertNotIn("status", skipped)
            finally:
                release.set()
            code, result = current.result(timeout=2)
            self.assertEqual(code, 200, result)
            code, disconnected = disconnect.result(timeout=2)
            self.assertEqual(code, 200, disconnected)
            self.assertFalse(disconnected["config"]["session_connected"])
        self.assertEqual(self.robot.model.reads, [(3, 202, 18)] * 2)
        self.assertEqual(self.robot.model.write_log, [])

    def test_old_poll_revision_cannot_read_new_peer_or_replay_previous_snapshot(self):
        self.enterContext(patch("mddriver.web.monotonic", return_value=100))
        initial = self.configuration()["connection_id"]
        settings = self.robot_settings(initial) | {"include_plan_id": False}
        code, first = self.request("/api/connection", settings)
        self.assertEqual(code, 200, first)
        revision = first["config"]["connection_id"]
        other = self.enterContext(FlexivSimulator())
        other.model.emergency_healthy = False
        code, switched = self.request("/api/connection", settings | {
            "connection_id": revision, "port": other.port,
        })
        self.assertEqual(code, 200, switched)
        current = switched["config"]["connection_id"]
        self.assertNotEqual(current, revision)
        self.assertFalse(switched["status"]["safety_ok"])
        code, stale = self.poll(revision)
        self.assertEqual(code, 409, stale)
        self.assertEqual(stale["connection_id"], current)
        self.assertNotIn("status", stale)
        code, present = self.poll(current)
        self.assertEqual(code, 200, present)
        if not present.get("skipped"):
            self.assertFalse(present["status"]["safety_ok"])
        self.assertEqual(self.robot.model.reads, [(3, 202, 18)])
        self.assertEqual(other.model.reads, [(3, 202, 18)])

    def test_poll_never_opens_an_unconnected_or_disconnected_pinned_session(self):
        initial = self.configuration()["connection_id"]
        with patch.object(ModbusClient, "__enter__", autospec=True) as open_session:
            code, empty = self.poll(initial)
            self.assertEqual(code, 409, empty)
            open_session.assert_not_called()

        code, connected = self.request("/api/connection", self.robot_settings(initial))
        self.assertEqual(code, 200, connected)
        revision = connected["config"]["connection_id"]
        # The same configured controller can be pinned by the CLI.
        self.server.can_configure = False
        with patch.object(ModbusClient, "read_holding", side_effect=ModbusError("socket lost")):
            code, lost = self.request("/api/status?include_plan_id=0")
        self.assertEqual(code, 502, lost)
        self.assertFalse(lost["session_connected"])
        with patch.object(ModbusClient, "__enter__", autospec=True) as open_session:
            code, disconnected = self.poll(revision)
            self.assertEqual(code, 409, disconnected)
            self.assertFalse(disconnected["session_connected"])
            self.assertNotIn("status", disconnected)
            open_session.assert_not_called()
        self.assertEqual(self.robot.model.write_log, [])

    def test_disconnected_web_requires_a_robot_before_status_or_start(self):
        initial = self.configuration()
        self.assertEqual(initial["mode"], "disconnected")
        self.assertTrue(initial["can_configure"])
        self.assertFalse(initial["start_allowed"])
        self.assertTrue(initial["supports_register_io"])
        self.assertFalse(initial["supports_coil_status"])
        self.assertFalse(initial["supports_single_coil_control"])
        self.assertEqual(initial["host"], "")
        self.assertEqual(initial["endpoint"], "")
        self.assertEqual(initial["port"], 502)
        self.assertEqual(initial["unit_id"], 1)
        self.assertEqual(initial["inputs"], asdict(Inputs()))
        self.assertEqual(initial["outputs"], asdict(Outputs()))
        with patch.object(ModbusClient, "__enter__", autospec=True) as connect:
            code, error = self.request("/api/status")
            self.assertEqual(code, 409, error)
            code, error = self.request(
                "/api/start",
                {"route_value": 19, "confirmed": True, "connection_id": initial["connection_id"]},
            )
            self.assertEqual(code, 409, error)
            connect.assert_not_called()

    def test_connect_reads_selected_peer_and_start_writes_only_to_that_peer(self):
        initial = self.configuration()
        alternate_robot = self.enterContext(FlexivSimulator(route_index=4, run_seconds=30))
        self.robot.model.plan_id = 37

        code, result = self.request(
            "/api/connection", self.robot_settings(initial["connection_id"])
        )

        self.assertEqual(code, 200, result)
        self.assertTrue(result["ok"], result)
        target = result["config"]
        self.assertEqual(target["mode"], "robot")
        self.assertEqual(target["host"], "127.0.0.1")
        self.assertEqual(target["port"], self.robot.port)
        self.assertEqual(target["input_int_base"], 20)
        self.assertEqual(target["route_address"], 28)
        self.assertEqual(target["unit_id"], 1)
        self.assertNotEqual(target["connection_id"], initial["connection_id"])
        self.assertEqual(result["status"]["plan_id"], 37)
        self.assertEqual(self.robot.model.write_log, [])
        self.assertEqual(alternate_robot.model.write_log, [])
        code, status = self.request("/api/status")
        self.assertEqual(code, 200, status)
        self.assertEqual(status["connection_id"], target["connection_id"])
        self.assertEqual(self.robot.model.reads, [(0x03, 202, 18)] * 2)
        self.assertEqual(self.robot.model.write_log, [])

        code, result = self.request(
            "/api/start",
            {"route_value": -37, "confirmed": True, "connection_id": target["connection_id"]},
        )

        self.assertEqual(code, 200, result)
        self.assertEqual(result["outcome"], "started")
        self.assertEqual(self.robot.model.last_route, -37)
        self.assertEqual(self.robot.model.plan_id, 11)
        self.assertIn((20, (11, 0)), self.robot.model.writes)
        self.assertIn((28, (0xFFDB, 0xFFFF)), self.robot.model.writes)
        self.assertEqual(alternate_robot.model.write_log, [])

    def test_connected_workbench_reuses_tcp_session_until_disconnect(self):
        opened = []
        enter = ModbusClient.__enter__

        def record_open(client):
            result = enter(client)
            opened.append(client)
            return result

        initial_id = self.configuration()["connection_id"]
        with patch.object(ModbusClient, "__enter__", record_open):
            code, result = self.request("/api/connection", self.robot_settings(initial_id))
            self.assertEqual(code, 200, result)
            active = result["config"]
            self.assertTrue(active["session_connected"])

            code, status = self.request("/api/status")
            self.assertEqual(code, 200, status)
            self.assertTrue(status["session_connected"])

            code, result = self.request(
                "/api/connection", self.robot_settings(active["connection_id"]) | {"plan_id": 12}
            )
            self.assertEqual(code, 200, result)
            active = result["config"]
            start = {"route_value": -37, "confirmed": True, "connection_id": active["connection_id"]}
            code, result = self.request("/api/start", start)
            self.assertEqual(code, 200, result)
            self.assertTrue(result["session_connected"])
            self.assertEqual(self.robot.model.plan_id, 12)
            self.assertEqual(len(opened), 1)
            self.assertTrue(opened[0].connected)

            code, result = self.request("/api/disconnect", {"connection_id": active["connection_id"]})
            self.assertEqual(code, 200, result)
            self.assertFalse(result["config"]["session_connected"])
            self.assertEqual(result["config"]["host"], active["host"])
            self.assertFalse(opened[0].connected)
            code, result = self.request("/api/start", start)
            self.assertEqual(code, 409, result)
            self.assertEqual(len(opened), 1)

    def test_read_only_connect_and_refresh_read_the_block_even_if_id_is_hidden(self):
        self.robot.model.plan_id = 37
        self.robot.model.motor_on = self.robot.model.program_request = True
        settings = self.robot_settings(self.configuration()["connection_id"])
        del settings["exclusive_control_word"]
        code, connected = self.request("/api/connection", settings | {"include_plan_id": False})
        self.assertEqual(code, 200, connected)
        code, refreshed = self.request("/api/status?include_plan_id=0")
        self.assertEqual(code, 200, refreshed)
        for payload in (connected, refreshed):
            status = payload["status"]
            self.assertIsNone(status["plan_id"])
            self.assertEqual(status["registers"], {str(i): 0x47 if i == 202 else 0 for i in range(202, 218)})
            self.assertTrue(status["remote"] and status["safety_ok"] and status["motor"])
        self.assertEqual(self.robot.model.reads, [(0x03, 202, 18)] * 2)
        config = connected["config"]
        self.assertFalse(config["exclusive_control_word"])
        self.assertFalse(config["start_allowed"])
        self.assertTrue(config["can_reconfigure"])
        code, result = self.request("/api/start", {
            "connection_id": config["connection_id"], "confirmed": True, "route_value": -37,
        })
        self.assertEqual(code, 409, result)
        self.assertEqual(self.robot.model.write_log, [])

    def test_communication_error_requires_explicit_reconnect(self):
        initial_id = self.configuration()["connection_id"]
        code, result = self.request("/api/connection", self.robot_settings(initial_id))
        self.assertEqual(code, 200, result)
        active_id = result["config"]["connection_id"]

        with patch.object(ModbusClient, "read_holding", side_effect=ModbusError("test socket lost")):
            code, result = self.request("/api/status")
        self.assertEqual(code, 502, result)
        self.assertFalse(result["session_connected"])

        with patch.object(ModbusClient, "__enter__", autospec=True) as connect:
            code, result = self.request("/api/status")
            self.assertEqual(code, 409, result)
            connect.assert_not_called()

        code, result = self.request("/api/connection", self.robot_settings(active_id))
        self.assertEqual(code, 200, result)
        self.assertTrue(result["config"]["session_connected"])

    def test_failed_probe_preserves_active_robot_and_connection_id(self):
        initial = self.configuration()
        code, result = self.request(
            "/api/connection", self.robot_settings(initial["connection_id"])
        )
        self.assertEqual(code, 200, result)
        target = result["config"]
        settings = self.robot_settings(target["connection_id"])

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            settings["port"] = unavailable.getsockname()[1]
            code, result = self.request("/api/connection", settings)

        self.assertEqual(code, 502, result)
        self.assertFalse(result["ok"], result)
        self.assertEqual(self.configuration(), target)
        self.assertEqual(self.robot.model.write_log, [])

    def test_status_does_not_open_modbus_while_another_operation_is_active(self):
        initial = self.configuration()
        code, result = self.request(
            "/api/connection", self.robot_settings(initial["connection_id"])
        )
        self.assertEqual(code, 200, result)
        with self.server.operation, patch.object(ModbusClient, "__enter__", autospec=True) as connect:
            code, error = self.request("/api/status")
            self.assertEqual(code, 409, error)
            self.assertIn("进行中", error["message"])
            connect.assert_not_called()

        code, status = self.request("/api/status")
        self.assertEqual(code, 200, status)

    def test_stale_start_after_each_switch_does_not_send_modbus_writes(self):
        initial = self.configuration()
        alternate_robot = self.enterContext(FlexivSimulator(route_index=4, run_seconds=30))
        original_request = {
            "route_value": 19,
            "confirmed": True,
            "connection_id": initial["connection_id"],
        }
        code, result = self.request(
            "/api/connection", self.robot_settings(initial["connection_id"])
        )
        self.assertEqual(code, 200, result)
        robot_id = result["config"]["connection_id"]
        code, error = self.request("/api/start", original_request)
        self.assertEqual(code, 409, error)

        alternate_settings = self.robot_settings(robot_id) | {"port": alternate_robot.port}
        code, result = self.request("/api/connection", alternate_settings)
        self.assertEqual(code, 200, result)
        self.assertEqual(result["config"]["mode"], "robot")
        self.assertEqual(result["config"]["port"], alternate_robot.port)
        self.assertNotEqual(result["config"]["connection_id"], robot_id)
        code, error = self.request("/api/start", original_request | {"connection_id": robot_id})
        self.assertEqual(code, 409, error)
        self.assertEqual(alternate_robot.model.write_log, [])
        self.assertEqual(self.robot.model.write_log, [])

    def test_connection_changes_require_valid_ipv4_and_same_origin(self):
        initial = self.configuration()
        settings = self.robot_settings(initial["connection_id"])

        code, result = self.request("/api/connection", settings | {"host": "127.0.0.999"})
        self.assertEqual(code, 400, result)
        code, result = self.request("/api/connection", settings, origin="https://example.com")
        self.assertEqual(code, 403, result)
        self.assertEqual(self.configuration(), initial)
        self.assertEqual(self.robot.model.write_log, [])

    def test_custom_mapping_writes_only_owned_words_and_configured_int_addresses(self):
        inputs = Inputs(start=15, allow_move=16, validate=22, motor_on=255, clear_error=20)
        outputs = Outputs(
            safety_ok=15, remote=16, request=37, running=53, paused=54, fault=55, motor=255
        )
        robot = self.enterContext(
            FlexivSimulator(route_index=4, run_seconds=30, inputs=inputs, outputs=outputs)
        )
        initial = self.configuration()
        settings = self.robot_settings(initial["connection_id"]) | {
            "port": robot.port,
            "inputs": asdict(inputs),
            "outputs": asdict(outputs),
        }

        code, result = self.request("/api/connection", settings)

        self.assertEqual(code, 200, result)
        target = result["config"]
        self.assertEqual(target["inputs"], asdict(inputs))
        self.assertEqual(target["outputs"], asdict(outputs))
        self.assertEqual(target["input_int_base"], 20)
        self.assertEqual(target["route_address"], 28)
        self.assertEqual(target["control_addresses"], [4, 5, 19])
        self.assertTrue(result["status"]["remote"])
        self.assertTrue(result["status"]["safety_ok"])
        self.assertEqual(result["status"]["registers"]["202"], 0x8000)
        self.assertEqual(result["status"]["registers"]["203"], 1)
        self.assertEqual(result["status"]["registers"]["217"], 0)
        self.assertTrue(all(fc == 3 and address >= 202 and address + count <= 220
                            for fc, address, count in robot.model.reads))
        self.assertEqual(robot.model.write_log, [])

        code, result = self.request(
            "/api/start",
            {"route_value": -37, "confirmed": True, "connection_id": target["connection_id"]},
        )

        self.assertEqual(code, 200, result)
        self.assertTrue(result["status"]["running"])
        self.assertTrue(result["status"]["motor"])
        self.assertEqual(robot.model.last_route, -37)
        self.assertEqual(robot.model.writes, [
            (4, (0,)), (5, (0,)), (19, (0,)),
            (5, (0x10,)), (5, (0,)), (19, (0x8000,)), (19, (0,)),
            (20, (11, 0)), (28, (0xFFDB, 0xFFFF)),
            (5, (0x40,)), (5, (0,)), (5, (1,)), (4, (0x8000,)), (4, (0,)),
        ])
        self.assertEqual(robot.model.control_word, 1 << 16)

    def test_invalid_mapping_is_rejected_before_modbus_connection(self):
        initial = self.configuration()
        settings = self.robot_settings(initial["connection_id"])
        invalid_mappings = (
            {"input_int_base": 16},
            {"input_int_base": 24},
            {"input_int_base": True},
            {"route_index": 16},
            {"exclusive_control_word": "true"},
            {"inputs": asdict(Inputs(start=2, allow_move=2))},
            {"outputs": asdict(Outputs(running=256))},
        )

        with patch.object(ModbusClient, "__enter__", autospec=True) as connect:
            for mapping in invalid_mappings:
                with self.subTest(mapping=mapping):
                    code, result = self.request("/api/connection", settings | mapping)
                    self.assertEqual(code, 400, result)
                    self.assertFalse(result["ok"], result)
            connect.assert_not_called()

        self.assertEqual(self.configuration(), initial)
        self.assertEqual(self.robot.model.write_log, [])

    def test_old_custom_mapping_requires_clear_error_bit_before_start(self):
        old_inputs = {"start": 6, "allow_move": 2, "validate": 3, "motor_on": 4}
        settings = self.robot_settings(self.configuration()["connection_id"]) | {"inputs": old_inputs}
        code, result = self.request("/api/connection", settings)
        self.assertEqual(code, 200, result)
        current = result["config"]
        self.assertIsNone(current["inputs"]["clear_error"])
        self.assertFalse(current["start_allowed"])
        self.assertTrue(current["can_reconfigure"])
        code, result = self.request("/api/start", {
            "route_value": 1, "confirmed": True, "connection_id": current["connection_id"],
        })
        self.assertEqual(code, 409, result)
        self.assertEqual(self.robot.model.write_log, [])
        settings.update(connection_id=current["connection_id"], inputs=old_inputs | {"clear_error": 7})
        code, result = self.request("/api/connection", settings)
        self.assertEqual(code, 200, result)
        self.assertTrue(result["config"]["start_allowed"])

    def test_live_settings_update_reuses_tcp_session_and_rejects_ip_or_port_change(self):
        opened = []
        enter = ModbusClient.__enter__

        def record_open(client):
            result = enter(client)
            opened.append(client)
            return result

        initial_id = self.configuration()["connection_id"]
        with patch.object(ModbusClient, "__enter__", record_open):
            # Connect using only TCP IP and port
            code, connected = self.request(
                "/api/connection",
                {"host": "127.0.0.1", "port": self.robot.port, "connection_id": initial_id},
            )
            self.assertEqual(code, 200, connected)
            active = connected["config"]
            self.assertTrue(active["session_connected"])
            self.assertEqual(active["plan_id"], 1)
            self.assertFalse(active["start_allowed"])
            self.assertEqual(len(opened), 1)

            # Updating IP or port via /api/settings is rejected
            code, bad_host = self.request(
                "/api/settings",
                {"host": "127.0.0.2", "connection_id": active["connection_id"]},
            )
            self.assertEqual(code, 400, bad_host)
            code, bad_port = self.request(
                "/api/settings",
                {"port": self.robot.port + 1, "connection_id": active["connection_id"]},
            )
            self.assertEqual(code, 400, bad_port)

            # Updating plan_id, route_index, exclusive_control_word reuses TCP without reconnecting
            code, updated = self.request(
                "/api/settings",
                {
                    "plan_id": 22,
                    "route_index": 4,
                    "exclusive_control_word": True,
                    "connection_id": active["connection_id"],
                },
            )
            self.assertEqual(code, 200, updated)
            active = updated["config"]
            self.assertEqual(active["plan_id"], 22)
            self.assertEqual(active["route_index"], 4)
            self.assertEqual(active["route_address"], 28)
            self.assertTrue(active["start_allowed"])
            self.assertEqual(len(opened), 1)

            code, started = self.request(
                "/api/start",
                {"route_value": 99, "confirmed": True, "connection_id": active["connection_id"]},
            )
            self.assertEqual(code, 200, started)
            self.assertEqual(self.robot.model.plan_id, 22)
            self.assertEqual(self.robot.model.last_route, 99)
            self.assertEqual(len(opened), 1)

    def test_web_multi_route_start_and_manual_arbitrary_address_writes(self):
        import struct

        initial_id = self.configuration()["connection_id"]
        # Connect read-only (exclusive_control_word=False); manual write works on connected TCP
        code, connected = self.request(
            "/api/connection",
            {"host": "127.0.0.1", "port": self.robot.port, "connection_id": initial_id},
        )
        self.assertEqual(code, 200, connected)
        active = connected["config"]
        self.assertTrue(active["manual_write_allowed"])

        # Manual write int 1 -> IntIn1 (HR 22-23)
        code, res_int = self.request(
            "/api/write",
            {"type": "int", "index": 1, "value": -12345, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 200, res_int)
        self.assertEqual(res_int["write"]["function"], "FC10")
        self.assertEqual(res_int["write"]["index"], 1)
        self.assertEqual(res_int["write"]["io_name"], "IntIn1")
        self.assertEqual(res_int["write"]["address"], 22)
        self.assertEqual(
            self.robot.model.holding_writes[22],
            (-12345 & 0xFFFF, (-12345 >> 16) & 0xFFFF),
        )

        # Manual write float 2 -> FloatIn2 (HR 56-57)
        code, res_float = self.request(
            "/api/write",
            {"type": "float", "index": 2, "value": 3.25, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 200, res_float)
        self.assertEqual(res_float["write"]["function"], "FC10")
        self.assertEqual(res_float["write"]["io_name"], "FloatIn2")
        self.assertEqual(
            self.robot.model.holding_writes[56],
            struct.unpack("<HH", struct.pack("<f", 3.25)),
        )

        # Manual write bool 1 -> BitIn1 (FC05 coil 65)
        code, res_bool = self.request(
            "/api/write",
            {"type": "bool", "index": 1, "value": True, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 200, res_bool)
        self.assertEqual(res_bool["write"]["function"], "FC05")
        self.assertEqual(res_bool["write"]["index"], 1)
        self.assertEqual(res_bool["write"]["io_name"], "BitIn1")
        self.assertEqual(res_bool["write"]["address"], 65)
        self.assertTrue(self.robot.model.coils[65])

        # Raw address payload remains supported for direct API callers
        code, res_raw = self.request(
            "/api/write",
            {"type": "bool", "address": 75, "value": False, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 200, res_raw)
        self.assertEqual(res_raw["write"]["io_name"], "BitIn11")
        self.assertFalse(self.robot.model.coils[75])

        # Invalid manual write (wrong value type or out-of-range index) rejected with 400
        code, bad_write = self.request(
            "/api/write",
            {"type": "int", "index": 1, "value": True, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 400, bad_write)
        code, bad_index = self.request(
            "/api/write",
            {"type": "int", "index": 16, "value": 1, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 400, bad_index)

        # Enable start control via /api/settings and start with logical IO index routes
        code, enabled = self.request(
            "/api/settings",
            {"exclusive_control_word": True, "plan_id": 15, "connection_id": active["connection_id"]},
        )
        self.assertEqual(code, 200, enabled)
        active = enabled["config"]
        code, started = self.request(
            "/api/start",
            {
                "routes": [
                    {"type": "int", "index": 4, "value": 7},
                    {"type": "float", "index": 0, "value": -2.5},
                    {"type": "bool", "index": 26, "value": True},
                ],
                "confirmed": True,
                "connection_id": active["connection_id"],
            },
        )
        self.assertEqual(code, 200, started)
        self.assertEqual(started["outcome"], "started")
        self.assertEqual(self.robot.model.plan_id, 15)
        self.assertEqual(self.robot.model.last_route, 7)
        self.assertEqual(
            self.robot.model.holding_writes[52],
            struct.unpack("<HH", struct.pack("<f", -2.5)),
        )
        self.assertTrue(self.robot.model.coils[90])
