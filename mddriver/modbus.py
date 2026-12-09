"""PyModbus adapter for Flexiv coils and holding registers."""

from __future__ import annotations

from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from socket import SHUT_RDWR
from struct import error as StructError
from time import sleep

from pymodbus.client import ModbusTcpClient
from pymodbus.exceptions import ModbusException
from pymodbus.pdu import ExceptionResponse, ModbusPDU

_POST_CONNECT_DELAY_SECONDS = 3.0


class ModbusError(Exception):
    """The peer could not complete a Modbus request."""


class ModbusResponseError(ModbusError):
    """The peer rejected this request in a complete, matching exception response."""


class _ShutdownTcpClient(ModbusTcpClient):
    """Release the socket even when PyModbus closes it while reading."""

    def close(self) -> None:
        try:
            if self.socket is not None:
                self.socket.shutdown(SHUT_RDWR)
        except OSError:
            # A peer that has already reset the connection may reject shutdown.
            pass
        finally:
            super().close()


def _error_text(error: Exception) -> str:
    return str(error).partition("\n")[0][:160] or type(error).__name__


class ModbusClient:
    def __init__(
        self,
        host: str,
        port: int,
        unit_id: int,
        timeout: float,
        *,
        trace_packet: Callable[[bool, bytes], bytes] | None = None,
    ):
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self._client = _ShutdownTcpClient(
            host, port=port, timeout=timeout, retries=0, trace_packet=trace_packet
        )

    def __enter__(self) -> ModbusClient:
        if self._client.connected:
            raise ModbusError("Modbus TCP 连接已经打开")
        message = (
            f"Modbus TCP 连接失败（{self.host}:{self.port}，Unit ID {self.unit_id}）"
        )
        try:
            connected = self._client.connect()
        except (ModbusException, OSError) as error:
            self.close()
            raise ModbusError(f"{message}.{_error_text(error)}") from error
        if not connected:
            self.close()
            raise ModbusError(message)
        try:
            sleep(_POST_CONNECT_DELAY_SECONDS)
        except BaseException:
            # __exit__ is not called if entry is interrupted.
            self.close()
            raise
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    @property
    def connected(self) -> bool:
        return self._client.connected

    def close(self) -> None:
        self._client.close()

    def read_coils(self, address: int, count: int) -> tuple[bool, ...]:
        self._validate_range(address, count, maximum_count=2000)
        with self._request(0x01, address, count):
            reply = self._client.read_coils(
                address, count=count, device_id=self.unit_id
            )
            self._require_response(reply, 0x01)
            if len(reply.bits) != ((count + 7) // 8) * 8:
                raise ModbusError("读取线圈的响应位数不匹配")
            return tuple(reply.bits[:count])

    def read_holding(self, address: int, count: int) -> tuple[int, ...]:
        self._validate_range(address, count, maximum_count=125)
        with self._request(0x03, address, count):
            reply = self._client.read_holding_registers(
                address, count=count, device_id=self.unit_id
            )
            self._require_response(reply, 0x03)
            if len(reply.registers) != count:
                raise ModbusError("读取保持寄存器的响应字数不匹配")
            return tuple(reply.registers)

    def write_coils(self, address: int, values: Sequence[bool]) -> None:
        count = len(values)
        self._validate_range(address, count, maximum_count=1968)
        if any(type(value) is not bool for value in values):
            raise ValueError("线圈值必须为布尔值")
        with self._request(0x0F, address, count):
            reply = self._client.write_coils(
                address, list(values), device_id=self.unit_id
            )
            self._require_response(reply, 0x0F)
            if reply.address != address or reply.count != count:
                raise ModbusError("写线圈应答的起始地址或数量不匹配")

    def write_single_coil(self, address: int, value: bool) -> None:
        self._validate_range(address, 1, maximum_count=1)
        if type(value) is not bool:
            raise ValueError("线圈值必须为布尔值")
        with self._request(0x05, address, 1):
            reply = self._client.write_coil(address, value, device_id=self.unit_id)
            self._require_response(reply, 0x05)
            if reply.address != address or reply.bits != [value]:
                raise ModbusError("写单线圈应答的地址或值不匹配")

    def write_holding(self, address: int, words: Sequence[int]) -> None:
        count = len(words)
        self._validate_range(address, count, maximum_count=123)
        if any(type(word) is not int or not 0 <= word <= 0xFFFF for word in words):
            raise ValueError("寄存器字必须是 0 至 65535 的整数")
        with self._request(0x10, address, count):
            reply = self._client.write_registers(
                address, list(words), device_id=self.unit_id
            )
            self._require_response(reply, 0x10)
            if reply.address != address or reply.count != count:
                raise ModbusError("写入响应的寄存器起始地址或数量不匹配")

    @contextmanager
    def _request(self, function: int, address: int, count: int) -> Generator[None, None, None]:
        try:
            if not self._client.connected:
                raise ModbusError("Modbus TCP 连接未打开")
            yield
        except (
            ModbusError,
            ModbusException,
            OSError,
            StructError,
            ValueError,
            IndexError,
        ) as error:
            message = (
                f"Modbus 0x{function:02X} 请求失败（地址 {address}，数量 {count}，"
                f"Unit ID {self.unit_id}).{_error_text(error)}"
            )
            if isinstance(error, ModbusResponseError):
                raise ModbusResponseError(message) from error
            self.close()
            raise ModbusError(message) from error

    def _require_response(self, reply: ModbusPDU, function: int) -> None:
        if not isinstance(reply, ModbusPDU):
            raise ModbusError("Modbus 响应缺失或格式无效")
        expected_function = (
            (function | 0x80) if isinstance(reply, ExceptionResponse) else function
        )
        if reply.function_code != expected_function or reply.dev_id != self.unit_id:
            raise ModbusError("Modbus 响应功能码或站号不匹配")
        if isinstance(reply, ExceptionResponse):
            raise ModbusResponseError(
                f"控制器返回 Modbus 异常码 0x{reply.exception_code:02X}"
            )

    @staticmethod
    def _validate_range(address: int, count: int, maximum_count: int) -> None:
        if not 0 <= address <= 0xFFFF or not 1 <= count <= maximum_count:
            raise ValueError("寄存器地址或数量超出 Modbus 范围")
        if address + count > 0x10000:
            raise ValueError("寄存器范围跨过 Modbus 最大地址")
