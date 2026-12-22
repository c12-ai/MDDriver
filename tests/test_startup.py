import time
import unittest
from unittest.mock import patch

from mddriver.config import Outputs, RobotConfig, WriteItem
from mddriver.modbus import ModbusClient, ModbusError
from mddriver.robot import RobotController
from tests.modbus_peer import FlexivSimulator


def make_controller(simulator, route_index=3):
    config = RobotConfig(
        host="127.0.0.1",
        port=simulator.port,
        plan_id=11,
        route_index=route_index,
        exclusive_control_word=True,
        io_timeout=1.0,
        step_timeout=1.0,
        poll_interval=0.01,
    )
    return RobotController(config)


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("mddriver.modbus.sleep"))

    def test_repeated_id_waits_for_slow_confirm_and_motion_enable_without_retrigger(self):
        with FlexivSimulator(run_seconds=30, plans_without_route=(15,)) as simulator:
            model = simulator.model
            model.motor_on = model.program_request = True
            model.plan_id = 15  # The previous cycle's echo is already present.
            controller = make_controller(simulator)
            rise, read = model._rise, model.read_holding
            edges = {}

            def delayed_edges(bit):
                edges.setdefault(bit, []).append(time.monotonic())
                if bit == 3 or (bit == 0 and time.monotonic() - edges[2][-1] < 0.080):
                    return
                rise(bit)

            def sample(address, count):
                if model.control_word & 8 and not model._plan_confirmed and time.monotonic() - edges[3][-1] >= 0.150:
                    rise(3)
                return read(address, count)

            with patch.object(model, "_rise", delayed_edges), patch.object(model, "read_holding", sample):
                result = controller.start(plan_id=15, routes=[WriteItem("bool", 76, True)])
            self.assertEqual(result["outcome"], "started", result)
            self.assertEqual([len(edges[bit]) for bit in (3, 2, 0)], [1, 1, 1])
            self.assertEqual(model.writes.count((20, (15, 0))), 1)
            self.assertEqual(model.control_word, (1 << 12) | (1 << 2))

    def test_start_aborts_if_feedback_changes_during_setup_or_enable(self):
        for stage, field, value in (
            ("setup", "program_request", False),
            ("confirm", "remote", False),
            ("release", "plan_id", 12),
            ("enable", "plan_id", 12),
            ("enable", "emergency_healthy", False),
            ("enable", "paused", True),
            ("enable", "motor_on", False),
            ("enable", "error", True),
        ):
            with self.subTest(stage=stage, field=field), FlexivSimulator(run_seconds=30) as simulator:
                model = simulator.model
                model.plan_id = 11
                model.motor_on = model.program_request = True
                write = model.write_holding

                def change_feedback(address, words, *, model=model, write=write, stage=stage, field=field, value=value):
                    prior = model.control_word
                    response = write(address, words)
                    if (
                        (stage == "setup" and address == 26)
                        or (stage == "confirm" and model.control_word == 8)
                        or (stage == "release" and prior == 8 and model.control_word == 0)
                        or (stage == "enable" and model.control_word == 4)
                    ):
                        setattr(model, field, value)
                    return response

                with patch.object(model, "write_holding", change_feedback):
                    result = make_controller(simulator).start(7)
                self.assertEqual(result["outcome"], "rejected", result)
                self.assertFalse(any(words[0] & 1 for address, words in model.writes if address == 4))
                self.assertEqual(model.control_word, 0)
                if stage == "setup":
                    self.assertNotIn((4, (8,)), model.writes)

    def test_status_reads_feedback_words_and_plan_id_registers(self):
        for outputs, address in (
            (Outputs(), 202),
            (Outputs(safety_ok=240, remote=241, request=242, running=243,
                     paused=244, fault=245, motor=255), 217),
        ):
            with self.subTest(address=address), FlexivSimulator(outputs=outputs) as simulator:
                simulator.model.plan_id = 0x12345
                simulator.model.program_request = True
                simulator.model.motor_on = True
                config = RobotConfig(host="127.0.0.1", port=simulator.port, outputs=outputs)
                status = RobotController(config).read_status()

                self.assertTrue(status.safety_ok)
                self.assertTrue(status.remote)
                self.assertTrue(status.request)
                self.assertTrue(status.motor)
                self.assertFalse(status.paused)
                self.assertFalse(status.running)
                self.assertFalse(status.fault)
                self.assertEqual(status.plan_id, 0x12345)
                self.assertEqual(simulator.model.reads, [(0x03, 202, 18)])
                expected = dict.fromkeys(range(202, 220), 0)
                expected.update({address: 0x47 if address == 202 else 0x8007,
                                                    218: 0x2345, 219: 0x0001})
                self.assertEqual(status.registers, expected)
                self.assertEqual(simulator.model.write_log, [])

    def test_signed_route_and_plan_are_written_before_the_confirm_and_start(self):
        route_value = -0x1234567
        with FlexivSimulator(run_seconds=30) as simulator:
            controller = make_controller(simulator)

            # The exclusively owned first word is initialized to 0. Other words stay intact.
            simulator.model.control_word = (1 << 5) | (1 << 255)
            result = controller.start(route_value)

            self.assertTrue(result["ok"], result)
            self.assertEqual(result["outcome"], "started")
            self.assertEqual(simulator.model.last_route, route_value)
            self.assertEqual(simulator.model.plan_id, 11)
            self.assertTrue(controller.read_status().running)

            self.assertEqual(simulator.model.writes, [
                (4, (0,)), (4, (64,)), (4, (0,)), (4, (16,)), (4, (0,)),
                (20, (11, 0)), (26, (0xBA99, 0xFEDC)),
                (4, (8,)), (4, (0,)), (4, (4,)), (4, (5,)), (4, (4,)),
            ])
            events = result["register_writes"]
            self.assertEqual([(row["address"], tuple(row["words"])) for row in events],
                             simulator.model.writes)
            self.assertTrue(all(row["acknowledged"] for row in events))
            times = [row["elapsed_ms"] for row in events]
            self.assertGreaterEqual(min(times), 0)
            self.assertEqual(times, sorted(times))
            # A changed ID still needs a full confirmation pulse and a separate motion-enable edge.
            self.assertGreaterEqual(times[7] - times[6], 50)
            self.assertGreaterEqual(times[8] - times[7], 120)
            self.assertGreaterEqual(times[9] - times[8], 80)
            self.assertGreaterEqual(times[10] - times[9], 100)
            self.assertEqual(simulator.model.control_word, (1 << 255) | (1 << 2))

    def test_unconfirmed_word_ownership_rejects_direct_start(self):
        with FlexivSimulator() as simulator:
            controller = RobotController(RobotConfig(host="127.0.0.1", port=simulator.port, exclusive_control_word=False))
            result = controller.start(3)
            self.assertEqual(result["outcome"], "rejected", result)
            self.assertEqual(simulator.model.write_log, [])

    def test_interlocks_reject_start_without_writing(self):
        for field, value in (
            ("remote", False),
            ("emergency_healthy", False),
            ("paused", True),
        ):
            with self.subTest(field=field), FlexivSimulator() as simulator:
                setattr(simulator.model, field, value)
                result = make_controller(simulator).start(7)
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["outcome"], "rejected")
                self.assertEqual(simulator.model.write_log, [])

    def test_only_a_clear_pulse_precedes_fault_recovery(self):
        for persistent in (False, True):
            with self.subTest(persistent=persistent), FlexivSimulator() as simulator:
                simulator.model.error = True
                simulator.model.persistent_fault = persistent
                result = make_controller(simulator).start(9)
                self.assertEqual(simulator.model.writes.count((4, (64,))), 1)
                self.assertEqual(result["ok"], not persistent, result)
                if persistent:
                    self.assertEqual(simulator.model.writes, [(4, (0,)), (4, (64,)), (4, (0,))])
                    self.assertEqual(simulator.model.control_word, 0)

    def test_running_plan_rejects_a_second_start_without_changing_route(self):
        with FlexivSimulator(run_seconds=30) as simulator:
            controller = make_controller(simulator)
            self.assertTrue(controller.start(3)["ok"])
            previous_writes = list(simulator.model.write_log)

            result = controller.start(4)

            self.assertFalse(result["ok"], result)
            self.assertEqual(result["outcome"], "rejected")
            self.assertEqual(simulator.model.last_route, 3)
            self.assertEqual(simulator.model.write_log, previous_writes)

    def test_mismatched_plan_echo_blocks_motion_permission_and_start(self):
        with FlexivSimulator() as simulator:
            simulator.model.motor_on = True
            simulator.model.program_request = True
            read = simulator.model.read_holding

            def stale_id(address, count):
                words = read(address, count)
                if address == 202 and count == 18:
                    assert isinstance(words, list)
                    words[-2:] = [0, 0]
                return words

            with patch.object(simulator.model, "read_holding", side_effect=stale_id):
                result = make_controller(simulator).start(9)
            self.assertFalse(result["ok"], result)
            self.assertIn((4, (8,)), simulator.model.writes)
            for address, words in simulator.model.writes:
                if address == 4:
                    self.assertEqual(words[0] & 0b101, 0)  # neither allow nor start

    def test_invalid_dint_values_do_not_write(self):
        with FlexivSimulator() as simulator:
            controller = make_controller(simulator)
            for route in (True, 1.5, "1", -(2**31) - 1, 2**31):
                with self.subTest(route=route):
                    result = controller.start(route)
                    self.assertFalse(result["ok"], result)
                    self.assertEqual(result["outcome"], "rejected")
            self.assertEqual(simulator.model.write_log, [])

    def test_lost_start_ack_inhibits_another_start(self):
        original_write = ModbusClient.write_holding

        def lose_start_ack(client, address, values):
            original_write(client, address, values)
            if address == 4 and values[0] & 1:
                raise ModbusError("test: lost response after delivery")

        with FlexivSimulator(run_seconds=0.05) as simulator:
            controller = make_controller(simulator)
            with patch.object(ModbusClient, "write_holding", lose_start_ack):
                result = controller.start(9)
            self.assertFalse(result["ok"], result)
            self.assertEqual(result["outcome"], "unknown")
            self.assertEqual(simulator.model.last_route, 9)
            previous_writes = list(simulator.model.write_log)
            self.assertEqual(simulator.model.writes.count((4, (5,))), 1)
            self.assertFalse(result["register_writes"][-1]["acknowledged"])
            self.assertEqual(tuple(result["register_writes"][-1]["words"]), (5,))

            time.sleep(0.08)
            self.assertFalse(controller.read_status().running)
            self.assertFalse(controller.start(10)["ok"])
            self.assertEqual(simulator.model.write_log, previous_writes)

    def test_multi_route_start_sends_int_float_and_bool_values(self):
        import struct

        with FlexivSimulator(run_seconds=30) as simulator:
            controller = make_controller(simulator)
            routes = [
                WriteItem("int", 26, 42),
                WriteItem("float", 52, 1.5),
                WriteItem("bool", 74, True),   # BitIn10 in HR 4 (shared with handshake word)
                WriteItem("bool", 80, True),   # BitIn16 in HR 5 (written via FC05 coil 80)
            ]
            result = controller.start(routes=routes)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["outcome"], "started")
            self.assertEqual(simulator.model.last_route, 42)
            # float 1.5 IEEE-754 little-endian words -> (0x0000, 0x3FC0)
            expected_float_words = struct.unpack("<HH", struct.pack("<f", 1.5))
            self.assertEqual(simulator.model.holding_writes[52], expected_float_words)
            # BitIn10 (bit 10) must be preserved alongside allow_move (bit 2)
            self.assertEqual(simulator.model.control_word & ((1 << 10) | (1 << 2)), (1 << 10) | (1 << 2))
            # Coil 80 written via FC05
            self.assertIn((0x05, 80, (1,)), simulator.model.write_log)
            self.assertTrue(simulator.model.coils[80])

    def test_route_conflicts_with_plan_or_handshake_bits_are_rejected(self):
        with FlexivSimulator() as simulator:
            controller = make_controller(simulator)
            for bad_route in (
                WriteItem("int", 20, 1),    # overlaps plan_id HR 20-21
                WriteItem("float", 4, 1.0), # overlaps control word HR 4
                WriteItem("bool", 64, True),# BitIn0 = start handshake bit
            ):
                with self.subTest(bad_route=bad_route):
                    result = controller.start(routes=[bad_route])
                    self.assertFalse(result["ok"], result)
                    self.assertEqual(result["outcome"], "rejected")
            self.assertEqual(simulator.model.write_log, [])
