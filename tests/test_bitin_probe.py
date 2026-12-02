import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, call, patch

from mddriver.bitin_probe import scan
from mddriver.modbus import ModbusClient, ModbusError


class BitInProbeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.client = Mock(spec=ModbusClient)
        self.client.connected = True
        self.idle = (False,) * 16
        self.client.read_coils.return_value = self.idle
        self.events = Mock()
        self.events.attach_mock(self.client, "client")
        self.sleep = self.events.sleep
        self.observe = self.events.observe

    def test_one_pulse_at_a_time_and_operator_can_stop_after_reset(self):
        self.observe.side_effect = ["BitIn7", "q"]
        scan(self.client, [7, 8, 9], 3, 1, observe=self.observe, sleep=self.sleep)
        self.assertEqual(self.events.mock_calls, [
            call.client.read_coils(0, 16),
            call.client.write_coils(7, (True,)),
            call.sleep(3),
            call.client.write_coils(7, (False,)),
            call.sleep(1),
            call.observe(7),
            call.client.read_coils(0, 16),
            call.client.write_coils(8, (True,)),
            call.sleep(3),
            call.client.write_coils(8, (False,)),
            call.sleep(1),
            call.observe(8),
        ])

    def test_single_bit_pulse_serializes_to_three_requests_on_one_socket(self):
        for function, on, off, on_ack, off_ack in (
            ("0F", "00 02 00 00 00 08 01 0F 00 07 00 01 01 01",
             "00 03 00 00 00 08 01 0F 00 07 00 01 01 00",
             "00 02 00 00 00 06 01 0F 00 07 00 01", "00 03 00 00 00 06 01 0F 00 07 00 01"),
            ("05", "00 02 00 00 00 06 01 05 00 07 FF 00", "00 03 00 00 00 06 01 05 00 07 00 00",
             "00 02 00 00 00 06 01 05 00 07 FF 00", "00 03 00 00 00 06 01 05 00 07 00 00"),
        ):
            adapter = ModbusClient("127.0.0.1", 502, unit_id=1, timeout=1)
            replies = [bytes.fromhex("00 01 00 00 00 05 01 01 02 01 00"),
                       bytes.fromhex(on_ack), bytes.fromhex(off_ack)]
            with (self.subTest(function=function), patch("socket.create_connection") as connect,
                  patch.object(adapter._client, "recv", side_effect=replies),
                  patch("mddriver.modbus.sleep"), adapter):
                scan(adapter, [7], 3, 1, sleep=self.sleep, function=function)
                connect.assert_called_once()
                self.assertEqual(connect.return_value.send.call_args_list, [
                    call(bytes.fromhex("00 01 00 00 00 06 01 01 00 00 00 10")),
                    call(bytes.fromhex(on)), call(bytes.fromhex(off)),
                ])

    def test_remote_running_and_paused_feedback_each_stop_before_writing(self):
        for bit in (1, 3, 4):
            with self.subTest(bit=bit):
                state = list(self.idle)
                state[bit] = True
                self.client.read_coils.return_value = tuple(state)
                with self.assertRaises(ModbusError):
                    scan(self.client, [7], 3, 1, sleep=self.sleep)
                self.client.write_coils.assert_not_called()

    def test_feedback_rechecked_before_next_pulse(self):
        running = list(self.idle)
        running[3] = True
        self.client.read_coils.side_effect = [self.idle, tuple(running)]
        with self.assertRaises(ModbusError):
            scan(self.client, [7, 8], 3, 1, sleep=self.sleep)
        self.assertEqual(self.client.write_coils.call_args_list, [
            call(7, (True,)), call(7, (False,)),
        ])

    def test_interrupt_while_high_restores_same_address(self):
        self.sleep.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            scan(self.client, [7, 8], 3, 1, sleep=self.sleep)
        self.assertEqual(self.client.write_coils.call_args_list, [
            call(7, (True,)), call(7, (False,)),
        ])

    def test_lost_connection_after_on_attempt_stops_without_reconnect_or_replay(self):
        def lost_ack(address, values):
            self.client.connected = False
            raise ModbusError("写入应答丢失")

        self.client.write_coils.side_effect = lost_ack
        with self.assertRaises(ModbusError):
            scan(self.client, [7, 8], 3, 1, sleep=self.sleep)
        self.client.write_coils.assert_called_once_with(7, (True,))
        self.client.read_coils.assert_called_once_with(0, 16)

    def test_reset_failure_stops_without_a_second_reset(self):
        self.client.write_coils.side_effect = [None, ModbusError("复位未确认")]
        with self.assertRaises(ModbusError):
            scan(self.client, [7, 8], 3, 1, sleep=self.sleep)
        self.assertEqual(self.client.write_coils.call_args_list, [
            call(7, (True,)), call(7, (False,)),
        ])
        self.client.read_coils.assert_called_once_with(0, 16)
