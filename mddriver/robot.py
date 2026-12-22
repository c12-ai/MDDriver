from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from threading import Lock
from time import monotonic, sleep

from .config import (
    CONTROL_ADDRESS,
    INPUT_BIT_COIL_BASE,
    INPUT_BIT_COUNT,
    INPUT_INT_BASE,
    OUTPUT_INT_BASE,
    STATUS_ADDRESS,
    STATUS_REGISTER_COUNT,
    RobotConfig,
    WriteItem,
    is_route_value,
)
from .modbus import ModbusClient, ModbusError, ModbusResponseError

# Application-side minimum dwell times after acknowledged writes (seconds).
# IntOut0 can retain the previous ID, so its value alone must never shorten a pulse.
_PLAN_SETUP = 0.050
_VALIDATE_HIGH = 0.120
_REPEAT_VALIDATE_HIGH = 0.200
_VALIDATE_LOW = 0.080
_ALLOW_MOVE_LEAD = 0.100


@dataclass(frozen=True)
class RobotStatus:
    remote: bool
    safety_ok: bool
    motor: bool
    request: bool
    running: bool
    paused: bool
    fault: bool
    plan_id: int | None
    registers: dict[int, int]

    def bit_out(self, bit: int) -> bool:
        """Read BitOut<bit> from the status words (HR 202 + bit // 16)."""
        return bool(self.registers[STATUS_ADDRESS + bit // 16] & (1 << (bit % 16)))


class StartRejected(Exception):
    """The current feedback does not support proceeding with startup."""


class RobotControlUnknown(Exception):
    """A robot control request may have reached the controller."""


def _int32_words(value: int) -> tuple[int, int]:
    return value & 0xFFFF, (value >> 16) & 0xFFFF


def _check_status(
    status: RobotStatus,
    *,
    idle: bool = True,
    motor: bool = False,
    clearing: bool = False,
) -> None:
    if not status.safety_ok:
        raise StartRejected("机器人反馈急停未解除")
    if not status.remote:
        raise StartRejected("机器人未处于 Modbus TCP 远程模式")
    if status.fault and not clearing:
        raise StartRejected("机器人反馈故障，请在现场处理")
    if status.paused or (idle and status.running):
        raise StartRejected("机器人已有程序运行或暂停，请检查当前任务")
    if motor and not status.motor:
        raise StartRejected("机器人反馈电机未使能")


def _rejected(message: str) -> dict:
    return {"ok": False, "outcome": "rejected", "message": message, "steps": []}


class RobotController:
    def __init__(self, config: RobotConfig):
        self.config = config
        self._lock = Lock()
        self._session: ModbusClient | None = None
        self.blocked_reason: str | None = None
        self.stop_count = 0

    @property
    def session_open(self) -> bool:
        session = self._session
        return session is not None and session.connected

    def _client(self) -> ModbusClient:
        config = self.config
        return ModbusClient(config.host, config.port, config.unit_id, config.io_timeout)

    def _read(
        self,
        client: ModbusClient,
        config: RobotConfig | None = None,
        *,
        include_plan_id: bool = True,
    ) -> RobotStatus:
        outputs = asdict((config or self.config).outputs)
        words = client.read_holding(STATUS_ADDRESS, STATUS_REGISTER_COUNT)
        registers = dict(
            enumerate(words if include_plan_id else words[:-2], start=STATUS_ADDRESS)
        )
        signals = {
            name: bool(registers[STATUS_ADDRESS + bit // 16] & (1 << (bit % 16)))
            for name, bit in outputs.items()
        }
        plan_id = None
        if include_plan_id:
            low, high = registers[OUTPUT_INT_BASE], registers[OUTPUT_INT_BASE + 1]
            plan_id = int.from_bytes(
                low.to_bytes(2, "little") + high.to_bytes(2, "little"),
                "little",
                signed=True,
            )
        return RobotStatus(**signals, plan_id=plan_id, registers=registers)

    def connect(
        self, config: RobotConfig | None = None, *, include_plan_id: bool = True
    ) -> RobotStatus:
        if not self._lock.acquire(blocking=False):
            raise StartRejected("已有机器人操作进行中")
        try:
            current = self.config
            selected = config or current
            if (selected.host, selected.port, selected.io_timeout) != (
                current.host,
                current.port,
                current.io_timeout,
            ):
                raise StartRejected("会话的 TCP 目标已变化")
            client = self._session
            if client is not None and client.connected:
                reused = True
                previous_unit_id = client.unit_id
                client.unit_id = selected.unit_id
            else:
                reused = False
                previous_unit_id = selected.unit_id
                client = self._client()
                client.unit_id = selected.unit_id
                self._session = client
                client.__enter__()

            try:
                status = self._read(client, selected, include_plan_id=include_plan_id)
            except ModbusResponseError:
                if reused:
                    client.unit_id = previous_unit_id
                raise
            except BaseException:
                client.close()
                raise
            self.config = selected
            return status
        finally:
            self._lock.release()

    def update_settings(
        self, selected: RobotConfig, *, include_plan_id: bool = True
    ) -> RobotStatus | None:
        if not self._lock.acquire(blocking=False):
            raise StartRejected("已有机器人操作进行中")
        try:
            current = self.config
            if (selected.host, selected.port, selected.io_timeout) != (
                current.host,
                current.port,
                current.io_timeout,
            ):
                raise StartRejected("修改 IP 或端口请先断开并重新连接")
            client = self._session
            if client is None or not client.connected:
                self.config = selected
                return None

            previous_unit_id = client.unit_id
            client.unit_id = selected.unit_id
            try:
                status = self._read(client, selected, include_plan_id=include_plan_id)
            except ModbusResponseError:
                client.unit_id = previous_unit_id
                raise
            except BaseException:
                client.close()
                raise
            self.config = selected
            return status
        finally:
            self._lock.release()

    def disconnect(self) -> None:
        with self._lock:
            if self._session is not None:
                self._session.close()

    @contextmanager
    def _using_client(self) -> Generator[ModbusClient, None, None]:
        session = self._session
        if session is None:
            with self._client() as client:
                yield client
            return

        if not session.connected:
            raise ModbusError("Modbus TCP 会话已断开，请重新连接机器人")
        try:
            yield session
        except ModbusResponseError:
            raise
        except ModbusError:
            session.close()
            raise

    def read_status(self, *, include_plan_id: bool = True) -> RobotStatus:
        if not self._lock.acquire(blocking=False):
            raise StartRejected("启动握手进行中")
        try:
            with self._using_client() as client:
                return self._read(client, include_plan_id=include_plan_id)
        finally:
            self._lock.release()

    def control(
        self, action: str, speed: int | None = None, *, resume_program: int | None = None
    ) -> tuple[str, RobotStatus]:
        if not self._lock.acquire(blocking=False):
            raise StartRejected("已有机器人操作进行中")
        try:
            with self._using_client() as client:
                status = self._read(client)
                if not status.safety_ok or not status.remote:
                    raise StartRejected("机械臂急停或远程模式反馈不允许操作")
                ready: Callable[[RobotStatus], bool]
                if action == "clear_errors":
                    if status.running or status.paused:
                        raise StartRejected("清除错误前须确认程序已停止")
                    bit = self.config.inputs.clear_error

                    def ready(state: RobotStatus) -> bool:
                        return not state.fault
                elif action == "stop":
                    bit = self.config.inputs.stop
                    if not (status.running or status.paused):
                        raise StartRejected("当前没有正在运行或暂停的程序")

                    def ready(state: RobotStatus) -> bool:
                        return not (state.running or state.paused)
                else:
                    if status.fault or self.blocked_reason is not None:
                        raise StartRejected(self.blocked_reason or "请先处理机械臂故障")
                    if action == "set_speed":
                        assert speed is not None
                        try:
                            client.write_holding(INPUT_INT_BASE + 2, _int32_words(speed))
                        except ModbusError as exc:
                            raise self._control_unknown("速度写入", exc) from exc
                        return "acknowledged", status
                    if action == "resume":
                        if not status.paused or not status.motor:
                            raise StartRejected("继续程序需要已暂停且电机已使能")
                        if resume_program is None or status.plan_id not in (0, resume_program):
                            raise StartRejected("无法确认当前暂停的程序与原程序一致")
                        bit = self.config.inputs.start

                        def ready(state: RobotStatus) -> bool:
                            return (
                                state.running
                                and not state.paused
                                and state.motor
                                and not state.fault
                                and state.plan_id == resume_program
                            )
                    else:
                        bit = self.config.inputs.pause
                        if status.paused:
                            return "confirmed", status
                        if not status.running:
                            raise StartRejected("当前没有正在运行的程序")

                        def ready(state: RobotStatus) -> bool:
                            return state.paused

                if bit is None:
                    raise StartRejected("请先配置此操作在 Elements 中实际绑定的 BitIn 位号")
                address = INPUT_BIT_COIL_BASE + bit
                try:
                    client.write_single_coil(address, False)
                    try:
                        client.write_single_coil(address, True)
                        deadline = monotonic() + self.config.step_timeout
                        while True:
                            status = self._read(client)
                            if not status.safety_ok or not status.remote:
                                raise StartRejected("等待操作反馈时远程或急停状态变化")
                            if ready(status):
                                break
                            if monotonic() >= deadline:
                                raise TimeoutError("等待机器人操作反馈超时")
                            sleep(self.config.poll_interval)
                    finally:
                        if client.connected:
                            client.write_single_coil(address, False)
                except (ModbusError, StartRejected, TimeoutError) as exc:
                    if isinstance(exc, ModbusError) and not isinstance(exc, ModbusResponseError):
                        client.close()
                    raise self._control_unknown("机器人操作", exc) from exc
                if action == "stop":
                    self.stop_count += 1
                return "confirmed", status
        finally:
            self._lock.release()

    def _control_unknown(self, operation: str, error: Exception) -> RobotControlUnknown:
        self.blocked_reason = "控制结果未确认。请现场核对机器人及控制输入后恢复控制。"
        return RobotControlUnknown(f"{operation}结果未确认。{error}")

    def _validate_start_routes(
        self, config: RobotConfig, route_items: tuple[WriteItem, ...]
    ) -> str | None:
        reserved_regs = {config.input_int_base, config.input_int_base + 1} | set(
            config.control_addresses
        )
        reserved_bits = {
            bit for bit in asdict(config.inputs).values() if bit is not None
        }
        for item in route_items:
            if item.value_type in ("int", "float"):
                span = {item.address, item.address + 1}
                if span & reserved_regs:
                    if item.io_name is not None:
                        return (
                            f"路由 {item.value_type} {item.io_index}（{item.io_name}，"
                            f"HR {item.address}–{item.address + 1}）与工程 ID 或握手控制字冲突"
                        )
                    return (
                        f"路由 {item.value_type} 地址 HR {item.address}–{item.address + 1} "
                        "与工程 ID 或握手控制字冲突"
                    )
            else:
                bit_index = item.bit_input_index
                if bit_index is not None and bit_index in reserved_bits:
                    return (
                        f"路由 bool {bit_index}（BitIn{bit_index}，线圈 {item.address}）"
                        "与启动握手控制位冲突"
                    )
        return None

    def write_bit_input(self, bit: int, value: bool) -> None:
        """Write one BitIn coil (FC05, coil 64 + bit) outside the startup control words."""
        if type(bit) is not int or not 0 <= bit < INPUT_BIT_COUNT:
            raise ValueError(f"BitIn 编号必须是 0–{INPUT_BIT_COUNT - 1}")
        if CONTROL_ADDRESS + bit // 16 in self.config.control_addresses:
            raise StartRejected(f"BitIn{bit} 属于启动握手控制字，不允许单独写入")
        if not self._lock.acquire(blocking=False):
            raise StartRejected("已有机器人操作进行中")
        try:
            with self._using_client() as client:
                client.write_single_coil(INPUT_BIT_COIL_BASE + bit, bool(value))
        finally:
            self._lock.release()

    def write_value(self, item: WriteItem) -> dict:
        if not self._lock.acquire(blocking=False):
            raise StartRejected("已有机器人操作进行中")
        try:
            if self.blocked_reason is not None:
                raise StartRejected(self.blocked_reason)
            started_at = monotonic()
            with self._using_client() as client:
                if item.value_type == "bool":
                    function = "FC05"
                    words = [1 if item.value else 0]
                    client.write_single_coil(item.address, bool(item.value))
                else:
                    function = "FC10"
                    encoded = item.to_words()
                    words = list(encoded)
                    client.write_holding(item.address, encoded)
                elapsed_ms = round((monotonic() - started_at) * 1000)
                status_dict: dict | None = None
                with suppress(ModbusError):
                    status_dict = asdict(self._read(client))
            addr_text = (
                f"线圈 {item.address}"
                if item.value_type == "bool"
                else f"HR {item.address}–{item.address + 1}"
            )
            value_text = (
                ("True (1)" if item.value else "False (0)")
                if item.value_type == "bool"
                else str(item.value)
            )
            message = (
                f"已通过 {function} 向 {item.value_type} {item.io_index}"
                f"（{item.io_name} · {addr_text}）写入 {value_text}。"
                if item.io_name is not None
                else f"已通过 {function} 向 {addr_text} 写入 {value_text}。"
            )
            return {
                "ok": True,
                "write": {
                    "function": function,
                    "type": item.value_type,
                    "index": item.io_index,
                    "io_name": item.io_name,
                    "address": item.address,
                    "value": item.value,
                    "words": words,
                    "label": item.label,
                    "acknowledged": True,
                    "elapsed_ms": elapsed_ms,
                },
                "message": message,
                "status": status_dict,
            }
        finally:
            self._lock.release()

    def start(
        self,
        route_value: int | None = None,
        *,
        routes: Sequence[WriteItem] | None = None,
        plan_id: int | None = None,
    ) -> dict:
        if plan_id is not None and (not is_route_value(plan_id) or plan_id < 1):
            return _rejected("工程 ID 必须是正的 32 位整数")
        if routes is None:
            if not is_route_value(route_value):
                return _rejected("路由值必须是有符号 32 位整数")
            route_items: tuple[WriteItem, ...] = (
                WriteItem("int", self.config.route_address, route_value),
            )
        else:
            route_items = tuple(routes)
            if not route_items:
                return _rejected("请至少填写一条路由值")
        if not self._lock.acquire(blocking=False):
            return _rejected("已有启动握手进行中")
        try:
            if self.blocked_reason is not None:
                return _rejected(self.blocked_reason)
            config = self.config if plan_id is None else replace(self.config, plan_id=plan_id)
            return self._start(config, route_items)
        finally:
            self._lock.release()

    def _start(self, config: RobotConfig, route_items: tuple[WriteItem, ...]) -> dict:
        inputs = config.inputs
        if config.control_blocked_reason:
            return _rejected(config.control_blocked_reason)
        conflict = self._validate_start_routes(config, route_items)
        if conflict is not None:
            return _rejected(conflict)
        clear_error = inputs.clear_error
        assert clear_error is not None
        steps = [
            {"label": label, "state": "pending"}
            for label in (
                "检查远程状态",
                "清除错误",
                "使能电机并等待程序请求",
                "写入工程 ID 与路由值",
                "确认工程 ID 回读",
                "允许运动并启动",
            )
        ]
        step = 0
        status: RobotStatus | None = None
        control_words: dict[int, int] = {}
        register_writes: list[dict] = []
        started_at = monotonic()
        start_attempted = False

        def read() -> RobotStatus:
            nonlocal status
            status = self._read(client)
            return status

        def hold_inputs(seconds: float, *, check_id: bool = False, check_request: bool = False) -> RobotStatus:
            """Keep the current word unchanged and sample again after the full dwell."""
            until = monotonic() + seconds
            while True:
                remaining = until - monotonic()
                if remaining > 0:
                    sleep(min(remaining, config.poll_interval, 0.050))
                final_sample = monotonic() >= until
                current = read()
                _check_status(current, motor=True)
                if check_request and not current.request:
                    raise StartRejected("确认前机器人已撤销程序请求")
                if check_id and current.plan_id != config.plan_id:
                    raise StartRejected("确认后的工程 ID 已变化")
                if final_sample:
                    return current

        def wait_for(
            description: str,
            ready: Callable[[RobotStatus], bool],
            *,
            idle: bool = True,
            motor: bool = False,
            clearing: bool = False,
        ) -> RobotStatus:
            deadline = monotonic() + config.step_timeout
            while True:
                current = read()
                _check_status(current, idle=idle, motor=motor, clearing=clearing)
                if ready(current):
                    return current
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise StartRejected(f"等待{description}超时")
                sleep(min(config.poll_interval, remaining))

        def write(
            address: int,
            words: tuple[int, ...],
            *,
            value_type: str | None = None,
            value: int | bool | float | None = None,
            io_name: str | None = None,
        ) -> None:
            entry: dict = {
                "function": "FC10",
                "address": address,
                "words": list(words),
                "acknowledged": False,
                "elapsed_ms": round((monotonic() - started_at) * 1000),
            }
            if value_type is not None:
                entry["type"] = value_type
                entry["value"] = value
            if io_name is not None:
                entry["io_name"] = io_name
            register_writes.append(entry)
            client.write_holding(address, words)
            entry["acknowledged"] = True

        def write_coil(address: int, value: bool, *, io_name: str | None = None) -> None:
            entry: dict = {
                "function": "FC05",
                "type": "bool",
                "value": value,
                "address": address,
                "words": [1 if value else 0],
                "acknowledged": False,
                "elapsed_ms": round((monotonic() - started_at) * 1000),
            }
            if io_name is not None:
                entry["io_name"] = io_name
            register_writes.append(entry)
            client.write_single_coil(address, value)
            entry["acknowledged"] = True

        def set_bit(bit: int, value: bool) -> None:
            address = CONTROL_ADDRESS + bit // 16
            mask = 1 << (bit % 16)
            current = control_words[address]
            updated = current | mask if value else current & ~mask
            if updated != current:
                write(address, (updated,))
                control_words[address] = updated

        def complete_step() -> None:
            nonlocal step
            steps[step]["state"] = "ok"
            step += 1

        def result(outcome: str, message: str) -> dict:
            return {
                "ok": outcome == "started",
                "outcome": outcome,
                "message": message,
                "steps": steps,
                "register_writes": register_writes,
                "status": asdict(status) if status is not None else None,
            }

        def unknown(message: str) -> dict:
            self.blocked_reason = (
                "控制结果未确认。请现场核对机器人及控制输入后恢复控制。"
            )
            return result("unknown", f"{message}.{self.blocked_reason}")

        try:
            with self._using_client() as client:
                try:
                    initial = read()
                    _check_status(initial, clearing=True)
                    complete_step()

                    # FC03 exposes robot outputs, so it cannot seed an FC10 input word.
                    # The operator has reserved the entire words for this controller.
                    for address in config.control_addresses:
                        write(address, (0,))
                        control_words[address] = 0
                    set_bit(clear_error, True)
                    current = wait_for(
                        "清错反馈", lambda state: not state.fault, clearing=True
                    )
                    set_bit(clear_error, False)
                    complete_step()

                    if not current.motor:
                        set_bit(inputs.motor_on, True)
                        wait_for("电机使能反馈", lambda state: state.motor)
                        set_bit(inputs.motor_on, False)
                    wait_for("程序请求", lambda state: state.request, motor=True)
                    complete_step()

                    write(
                        config.input_int_base,
                        _int32_words(config.plan_id),
                        value_type="int",
                        value=config.plan_id,
                        io_name="IntIn0",
                    )
                    for item in route_items:
                        if item.value_type in ("int", "float"):
                            write(
                                item.address,
                                item.to_words(),
                                value_type=item.value_type,
                                value=item.value,
                                io_name=item.io_name,
                            )
                        else:
                            bit_index = item.bit_input_index
                            if (
                                bit_index is not None
                                and (CONTROL_ADDRESS + bit_index // 16) in control_words
                            ):
                                set_bit(bit_index, bool(item.value))
                            else:
                                write_coil(
                                    item.address,
                                    bool(item.value),
                                    io_name=item.io_name,
                                )
                    complete_step()

                    before_confirm = hold_inputs(_PLAN_SETUP, check_request=True)
                    repeated = config.plan_id in (initial.plan_id, before_confirm.plan_id)
                    set_bit(inputs.validate, True)
                    echo = hold_inputs(_REPEAT_VALIDATE_HIGH if repeated else _VALIDATE_HIGH)
                    if echo.plan_id != config.plan_id:
                        wait_for(
                            "工程 ID 回读",
                            lambda state: state.plan_id == config.plan_id,
                            motor=True,
                        )
                    set_bit(inputs.validate, False)
                    hold_inputs(_VALIDATE_LOW, check_id=True)
                    complete_step()

                    set_bit(inputs.allow_move, True)
                    hold_inputs(_ALLOW_MOVE_LEAD, check_id=True)
                    start_attempted = True
                    set_bit(inputs.start, True)
                    wait_for(
                        "程序运行反馈",
                        lambda state: state.running and state.plan_id == config.plan_id,
                        idle=False,
                        motor=True,
                    )
                    set_bit(inputs.start, False)
                    complete_step()
                except StartRejected:
                    for address, word in control_words.items():
                        keep = 0
                        if (
                            start_attempted
                            and address == CONTROL_ADDRESS + inputs.allow_move // 16
                        ):
                            keep = word & (1 << (inputs.allow_move % 16))
                        if keep != word:
                            write(address, (keep,))
                            control_words[address] = keep
                    raise
        except (StartRejected, ModbusError) as exc:
            steps[step]["state"] = "error"
            if start_attempted or (register_writes and isinstance(exc, ModbusError)):
                return unknown(str(exc))
            return result("rejected", str(exc))

        return result("started", f"已收到方案 {config.plan_id} 的程序运行反馈。")
