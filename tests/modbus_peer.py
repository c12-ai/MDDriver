"""Loopback Flexiv peer fixture for exercising the Modbus TCP startup handshake."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass

from pymodbus.constants import ExcCodes
from pymodbus.datastore import ModbusDeviceContext, ModbusServerContext
from pymodbus.server import ModbusTcpServer

from mddriver.config import (
    CONTROL_ADDRESS,
    INPUT_INT_COUNT,
    STATUS_ADDRESS,
    STATUS_REGISTER_COUNT,
    Inputs,
    Outputs,
    RobotConfig,
)


class _FlexivModel:
    def __init__(self, config: RobotConfig, run_seconds: float, plans_without_route: tuple[int, ...]):
        self.route_address = config.route_address
        self.input_int_base = config.input_int_base
        self.run_seconds = run_seconds
        self.plans_without_route = plans_without_route
        self._inputs = config.inputs
        self._outputs = config.outputs
        self.emergency_healthy = True
        self.remote = True
        self.program_request = False
        self.paused = False
        self.error = False
        self.persistent_fault = False
        self.clear_feedback_on_finish = False
        self.motor_on = False
        self.plan_id = 0
        self.last_route: int | None = None
        self.control_word = 0
        self.coils: dict[int, bool] = {}
        self.holding_writes: dict[int, tuple[int, ...]] = {}
        self.vision_bits: set[int] = set()  # BitOut numbers the simulated robot currently holds high
        self.reads: list[tuple[int, int, int]] = []
        self.write_log: list[tuple[int, int, tuple[int, ...]]] = []
        self._pending_plan_id: int | None = None
        self._pending_route: int | None = None
        self._pending_custom_route = False
        self._plan_confirmed = False
        self._running_until: float | None = None
        self._paused_remaining: float | None = None
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        deadline = self._running_until
        return deadline is not None and time.monotonic() < deadline

    @property
    def writes(self) -> list[tuple[int, tuple[int, ...]]]:
        return [(address, values) for fc, address, values in self.write_log if fc == 0x10]

    def read_holding(self, address: int, count: int) -> list[int] | ExcCodes:
        if address < STATUS_ADDRESS or count < 1 or address + count > STATUS_ADDRESS + STATUS_REGISTER_COUNT:
            return ExcCodes.ILLEGAL_ADDRESS
        with self._lock:
            self.reads.append((0x03, address, count))
            self._finish_if_due()
            outputs = self._outputs
            signals = {
                outputs.safety_ok: self.emergency_healthy,
                outputs.remote: self.remote,
                outputs.request: self.program_request,
                outputs.running: self.running,
                outputs.paused: self.paused,
                outputs.fault: self.error,
                outputs.motor: self.motor_on,
            }
            feedback = [0] * 16
            for bit, active in signals.items():
                if active:
                    feedback[bit // 16] |= 1 << (bit % 16)
            for bit in self.vision_bits:
                feedback[bit // 16] |= 1 << (bit % 16)
            feedback.extend([self.plan_id & 0xFFFF, (self.plan_id >> 16) & 0xFFFF])
            offset = address - STATUS_ADDRESS
            return feedback[offset : offset + count]

    def write_holding(self, address: int, words: tuple[int, ...]) -> ExcCodes | None:
        control = CONTROL_ADDRESS <= address < CONTROL_ADDRESS + 16 and len(words) == 1
        two_word = 0 <= address <= 370 and len(words) == 2
        if not (control or two_word):
            return ExcCodes.ILLEGAL_ADDRESS
        with self._lock:
            self._finish_if_due()
            self.write_log.append((0x10, address, words))
            self.holding_writes[address] = words
            if control:
                shift = 16 * (address - CONTROL_ADDRESS)
                previous = self.control_word >> shift & 0xFFFF
                self.control_word = (self.control_word & ~(0xFFFF << shift)) | (words[0] << shift)
                rising = words[0] & ~previous
                for bit in range(16):
                    if rising & (1 << bit):
                        self._rise(shift + bit)
            elif address == self.input_int_base:
                self._pending_plan_id = _signed_dint(words)
            elif address == self.route_address:
                self._pending_route = _signed_dint(words)
                self._pending_custom_route = True
            else:
                self._pending_custom_route = True

    def read_coils(self, address: int, count: int) -> list[bool] | ExcCodes:
        if count <= 0 or address < 0 or address + count > 0x10000:
            return ExcCodes.ILLEGAL_ADDRESS
        with self._lock:
            self._finish_if_due()
            return [self.coils.get(address + offset, False) for offset in range(count)]

    def write_coil(self, address: int, value: bool) -> ExcCodes | None:
        if not 0 <= address <= 0xFFFF:
            return ExcCodes.ILLEGAL_ADDRESS
        with self._lock:
            self._finish_if_due()
            flag = bool(value)
            self.write_log.append((0x05, address, (1 if flag else 0,)))
            self.coils[address] = flag
            self._pending_custom_route = True
            if 64 <= address < 320:
                bit = address - 64
                previous = bool(self.control_word & (1 << bit))
                if flag:
                    self.control_word |= 1 << bit
                else:
                    self.control_word &= ~(1 << bit)
                if flag and not previous:
                    self._rise(bit)

    def _rise(self, address: int) -> None:
        if not self.emergency_healthy or not self.remote:
            return
        inputs = self._inputs
        if address == inputs.clear_error and not self.persistent_fault:
            self.error = False
        if address == inputs.pause and self.running:
            assert self._running_until is not None
            self._paused_remaining = self._running_until - time.monotonic()
            self._running_until = None
            self.paused = True
        if address == inputs.stop and (self.running or self.paused):
            self._running_until = time.monotonic() - 1
            self.paused = False
            self._paused_remaining = None
            self._finish_if_due()
        if (
            address == inputs.start
            and self.paused
            and self._paused_remaining is not None
            and not self.error
            and self.motor_on
            and self.control_word & (1 << inputs.allow_move)
        ):
            self._running_until = time.monotonic() + self._paused_remaining
            self._paused_remaining = None
            self.paused = False
        if self.error or self.running or self.paused:
            return
        if address == inputs.motor_on and not self.motor_on:
            self.motor_on = True
            self.program_request = True
        if not self.motor_on:
            return
        has_route = (
            self._pending_route is not None
            or self._pending_custom_route
            or self._pending_plan_id in self.plans_without_route
        )
        if (
            address == inputs.validate
            and self.program_request
            and self._pending_plan_id is not None
            and self._pending_plan_id > 0
            and has_route
        ):
            self.plan_id = self._pending_plan_id
            self._plan_confirmed = True
        if (
            address == inputs.start
            and self.control_word & (1 << inputs.allow_move)
            and self._plan_confirmed
            and has_route
        ):
            self.last_route = self._pending_route
            self.program_request = False
            self._running_until = time.monotonic() + self.run_seconds

    def _finish_if_due(self) -> None:
        if self._running_until is not None and not self.running:
            self._running_until = None
            if self.clear_feedback_on_finish:
                self.plan_id = 0
                self.motor_on = False
            self.program_request = self.motor_on
            self._pending_plan_id = None
            self._pending_route = None
            self._pending_custom_route = False
            self._plan_confirmed = False


def _signed_dint(words: tuple[int, ...]) -> int:
    low, high = words
    value = low | (high << 16)
    return value - (1 << 32) if high & 0x8000 else value


class _FlexivContext(ModbusDeviceContext):
    def __init__(self, model: _FlexivModel):
        super().__init__()
        self.model = model

    def getValues(self, func_code: int, address: int, count: int = 1):
        # Keep the PDU address unchanged, as the Flexiv mapping is zero-based.
        if func_code == 0x03:
            return self.model.read_holding(address, count)
        if func_code in (0x01, 0x05):
            return self.model.read_coils(address, count)
        return ExcCodes.ILLEGAL_FUNCTION

    def setValues(self, func_code: int, address: int, values: list[int] | list[bool]):
        if func_code == 0x10:
            return self.model.write_holding(address, tuple(int(v) for v in values))
        if func_code == 0x05 and len(values) == 1:
            return self.model.write_coil(address, bool(values[0]))
        return ExcCodes.ILLEGAL_FUNCTION


@dataclass(frozen=True)
class _RunningServer:
    loop: asyncio.AbstractEventLoop
    stop: asyncio.Event
    port: int


class FlexivSimulator:
    def __init__(
        self,
        route_index: int = 3,
        run_seconds: float = 3.0,
        *,
        inputs: Inputs | None = None,
        outputs: Outputs | None = None,
        plans_without_route: tuple[int, ...] = (),
    ):
        if not 2 <= route_index <= INPUT_INT_COUNT - 1:
            raise ValueError(f"模拟路由索引必须是 2 至 {INPUT_INT_COUNT - 1}")
        if not math.isfinite(run_seconds) or run_seconds <= 0:
            raise ValueError("模拟运行时长必须为正")
        self.model = _FlexivModel(
            RobotConfig(route_index=route_index, inputs=inputs or Inputs(), outputs=outputs or Outputs()),
            run_seconds,
            plans_without_route,
        )
        self._server: _RunningServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("模拟器尚未启动")
        return self._server.port

    def __enter__(self) -> FlexivSimulator:
        if self._server is not None:
            raise RuntimeError("模拟器已启动")
        ready: Future[_RunningServer] = Future()
        self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True)
        self._thread.start()
        try:
            self._server = ready.result()
        except Exception:
            self._thread.join()
            self._thread = None
            raise
        return self

    def __exit__(self, *exc_info: object) -> None:
        if self._server is not None and self._thread is not None:
            self._server.loop.call_soon_threadsafe(self._server.stop.set)
            self._thread.join()
            self._server = None
            self._thread = None

    def _run(self, ready: Future[_RunningServer]) -> None:
        try:
            asyncio.run(self._serve(ready))
        except Exception as error:
            if ready.done():
                raise
            ready.set_exception(error)

    async def _serve(self, ready: Future[_RunningServer]) -> None:
        context = ModbusServerContext(devices={1: _FlexivContext(self.model)}, single=False)
        server = ModbusTcpServer(context, address=("127.0.0.1", 0))
        try:
            await server.serve_forever(background=True)
            assert isinstance(server.transport, asyncio.Server)
            assert server.transport.sockets
            port = server.transport.sockets[0].getsockname()[1]
            stop = asyncio.Event()
            ready.set_result(_RunningServer(asyncio.get_running_loop(), stop, port))
            await stop.wait()
        finally:
            await server.shutdown()
