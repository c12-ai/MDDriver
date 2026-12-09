import socket
import struct
import unittest
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from unittest.mock import call, patch

from pymodbus.pdu.register_message import (
    ReadHoldingRegistersResponse,
    WriteMultipleRegistersResponse,
)

from mddriver.config import RobotConfig
from mddriver.modbus import ModbusClient, ModbusError, ModbusResponseError
from mddriver.robot import RobotController


def feedback_frame(transaction, bit_word, low_id=0, high_id=0):
    words = [bit_word] + [0] * 15 + [low_id, high_id]
    return struct.pack(">HHHBBB18H", transaction, 0, 39, 1, 3, 36, *words)


class ModbusTransportTests(unittest.TestCase):
    def test_feedback_registers_and_optional_plan_feedback_share_one_session(self):
        # Synthetic FC03 samples. Change unrelated bits first, then lower BitOut0.
        responses = [
            feedback_frame(1, 0x0047),
            feedback_frame(2, 0xFF01),
            feedback_frame(3, 0xFF00),
            feedback_frame(4, 0x0047, 0x23, 1),
        ]
        config = RobotConfig()
        controller = RobotController(config)
        adapter = ModbusClient(config.host, config.port, config.unit_id, config.io_timeout)
        with (patch("socket.create_connection") as dial,
              patch.object(controller, "_client", return_value=adapter),
              patch.object(adapter._client, "recv", side_effect=responses),
              patch("mddriver.modbus.sleep")):
            try:
                initial = controller.connect(include_plan_id=False)
                self.assertIsNone(initial.plan_id)
                self.assertEqual(initial.registers, dict.fromkeys(range(202, 218), 0) | {202: 0x47})
                self.assertEqual(
                    (initial.safety_ok, initial.remote, initial.request, initial.running,
                     initial.paused, initial.fault, initial.motor),
                    (True, True, True, False, False, False, True),
                )
                other_bits_changed = controller.read_status(include_plan_id=False)
                self.assertEqual(other_bits_changed.registers, dict.fromkeys(range(202, 218), 0) | {202: 0xFF01})
                self.assertTrue(other_bits_changed.safety_ok)
                estop = controller.read_status(include_plan_id=False)
                self.assertEqual(estop.registers, dict.fromkeys(range(202, 218), 0) | {202: 0xFF00})
                self.assertFalse(estop.safety_ok)
                full = controller.read_status()
                self.assertTrue(full.safety_ok)
                self.assertEqual(full.plan_id, 0x10023)
                self.assertEqual(full.registers, dict.fromkeys(range(202, 220), 0) | {202: 0x47, 218: 0x23, 219: 1})
                sent = [invocation.args[0].hex(" ")
                        for invocation in dial.return_value.send.call_args_list]
                self.assertEqual(sent, [
                    "00 01 00 00 00 06 01 03 00 ca 00 12",
                    "00 02 00 00 00 06 01 03 00 ca 00 12",
                    "00 03 00 00 00 06 01 03 00 ca 00 12",
                    "00 04 00 00 00 06 01 03 00 ca 00 12",
                ])
                dial.assert_called_once()
            finally:
                controller.disconnect()

    def test_fc03_exception_keeps_existing_stream_for_next_read(self):
        replies = [
            feedback_frame(1, 0x0047),
            bytes.fromhex("00 02 00 00 00 03 01 83 06"),
            feedback_frame(3, 0xFF01),
        ]
        controller = RobotController(RobotConfig())
        adapter = controller._client()
        with (patch("socket.create_connection") as dial,
              patch.object(controller, "_client", return_value=adapter),
              patch.object(adapter._client, "recv", side_effect=replies),
              patch("mddriver.modbus.sleep") as delay):
            try:
                self.assertTrue(controller.connect(include_plan_id=False).safety_ok)
                with self.assertRaises(ModbusResponseError):
                    controller.read_status(include_plan_id=False)
                self.assertTrue(controller.session_open)
                dial.return_value.close.assert_not_called()
                recovered = controller.read_status(include_plan_id=False)
                self.assertTrue(recovered.safety_ok)
                self.assertEqual(recovered.registers, dict.fromkeys(range(202, 218), 0) | {202: 0xFF01})
                self.assertEqual([c.args[0].hex(" ") for c in dial.return_value.send.call_args_list], [
                    "00 01 00 00 00 06 01 03 00 ca 00 12",
                    "00 02 00 00 00 06 01 03 00 ca 00 12",
                    "00 03 00 00 00 06 01 03 00 ca 00 12",
                ])
                dial.assert_called_once()
                delay.assert_called_once_with(3.0)
            finally:
                controller.disconnect()

    def test_mismatched_exception_function_does_not_qualify_as_a_controller_rejection(self):
        controller = RobotController(RobotConfig())
        adapter = controller._client()
        with (patch("socket.create_connection") as dial,
              patch.object(controller, "_client", return_value=adapter),
              patch.object(adapter._client, "recv",
                           return_value=bytes.fromhex("00 01 00 00 00 03 01 81 06")),
              patch("mddriver.modbus.sleep")):
            with self.assertRaises(ModbusError) as failed:
                controller.connect(include_plan_id=False)
            self.assertNotIsInstance(failed.exception, ModbusResponseError)
            self.assertFalse(controller.session_open)
            dial.return_value.send.assert_called_once_with(bytes.fromhex("00 01 00 00 00 06 01 03 00 CA 00 12"))

    def test_fc10_payloads_carry_whole_control_word_and_low_word_first_integer(self):
        replies = [
            bytes.fromhex("00 01 00 00 00 06 01 10 00 04 00 01"),
            bytes.fromhex("00 02 00 00 00 06 01 10 00 1a 00 02"),
        ]
        client = ModbusClient("127.0.0.1", 502, unit_id=1, timeout=1)
        with (patch("socket.create_connection") as dial,
              patch.object(client._client, "recv", side_effect=replies),
              patch("mddriver.modbus.sleep"), client):
            client.write_holding(4, (0x8000,))
            client.write_holding(26, (0xBA99, 0xFEDC))
            self.assertEqual([call.args[0].hex(" ") for call in dial.return_value.send.call_args_list], [
                "00 01 00 00 00 09 01 10 00 04 00 01 02 80 00",
                "00 02 00 00 00 0b 01 10 00 1a 00 02 04 ba 99 fe dc",
            ])

    def test_waits_once_between_tcp_connect_and_requests(self):
        client = ModbusClient("127.0.0.1", 502, unit_id=1, timeout=0.1)
        with patch.object(client, "_client") as transport, patch("mddriver.modbus.sleep") as delay:
            transport.connected = False

            def connect():
                transport.connected = True
                return True

            transport.connect.side_effect = connect
            transport.attach_mock(delay, "connection_delay")
            transport.read_holding_registers.return_value = ReadHoldingRegistersResponse(
                registers=[7], dev_id=1
            )
            transport.write_registers.return_value = WriteMultipleRegistersResponse(
                address=20, count=1, dev_id=1
            )

            with client:
                self.assertEqual(client.read_holding(160, 1), (7,))
                client.write_holding(20, (9,))

            self.assertEqual(transport.mock_calls, [
                call.connect(),
                call.connection_delay(3.0),
                call.read_holding_registers(160, count=1, device_id=1),
                call.write_registers(20, [9], device_id=1),
                call.close(),
            ])

    def test_failed_connect_closes_without_waiting(self):
        for error in (None, OSError("connect failed")):
            with self.subTest(error=error):
                client = ModbusClient("127.0.0.1", 502, unit_id=1, timeout=0.1)
                with (patch.object(client, "_client") as transport,
                      patch("mddriver.modbus.sleep") as delay):
                    transport.connected = False
                    transport.connect.return_value = False
                    transport.connect.side_effect = error

                    with self.assertRaises(ModbusError), client:
                        self.fail("failed TCP connect entered the client context")

                    delay.assert_not_called()
                    transport.close.assert_called_once_with()

    def test_interrupted_wait_closes_socket(self):
        client = ModbusClient("127.0.0.1", 502, unit_id=1, timeout=0.1)
        with (patch.object(client, "_client") as transport,
              patch("mddriver.modbus.sleep", side_effect=KeyboardInterrupt) as delay):
            transport.connected = False
            transport.connect.return_value = True

            with self.assertRaises(KeyboardInterrupt), client:
                self.fail("interrupted wait entered the client context")

            delay.assert_called_once_with(3.0)
            transport.close.assert_called_once_with()

    def test_read_timeout_closes_socket_without_sending_again(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(1)
            host, port = listener.getsockname()

            client = ModbusClient(host, port, unit_id=1, timeout=0.1)
            connect = client._client.connect
            connected_at = None

            def record_connect():
                nonlocal connected_at
                connected = connect()
                if connected and connected_at is None:
                    connected_at = monotonic()
                return connected

            with patch.object(client._client, "connect", side_effect=record_connect), client:
                self.assertIsNotNone(connected_at)
                assert connected_at is not None
                self.assertGreaterEqual(monotonic() - connected_at, 3.0)
                with self.assertRaises(ModbusError):
                    client.read_holding(160, 1)

                peer, _ = listener.accept()
                with peer, peer.makefile("rb") as incoming:
                    peer.settimeout(1)
                    request = incoming.read(12)
                    _, protocol, length, unit, function, address, count = struct.unpack(
                        ">HHHBBHH", request
                    )
                    self.assertEqual((protocol, length, unit, function, address, count),
                                     (0, 6, 1, 3, 160, 1))
                    self.assertEqual(incoming.read(1), b"")

    def test_timeout_after_good_snapshot_closes_real_stream_and_does_not_reconnect(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            listener.settimeout(2)
            host, port = listener.getsockname()
            controller = RobotController(RobotConfig(host=host, port=port, io_timeout=0.20))

            def peer():
                stream, _ = listener.accept()
                with stream, stream.makefile("rb") as incoming:
                    stream.settimeout(2)
                    first = incoming.read(12)
                    stream.sendall(feedback_frame(1, 0x0047))
                    second = incoming.read(12)
                    # Leave this read unanswered until the client's receive deadline.
                    return first, second, incoming.read()

            with (ThreadPoolExecutor(max_workers=1) as pool,
                  patch("socket.create_connection", wraps=socket.create_connection) as dial,
                  patch("mddriver.modbus.sleep")):
                observed = pool.submit(peer)
                try:
                    self.assertTrue(controller.connect(include_plan_id=False).safety_ok)
                    with self.assertRaises(ModbusError) as failed:
                        controller.read_status(include_plan_id=False)
                    self.assertNotIsInstance(failed.exception, ModbusResponseError)
                    self.assertFalse(controller.session_open)
                    with self.assertRaises(ModbusError):
                        controller.read_status(include_plan_id=False)
                finally:
                    controller.disconnect()
                self.assertEqual(observed.result(timeout=2), (
                    bytes.fromhex("00 01 00 00 00 06 01 03 00 ca 00 12"),
                    bytes.fromhex("00 02 00 00 00 06 01 03 00 ca 00 12"),
                    b"",
                ))
                dial.assert_called_once()
