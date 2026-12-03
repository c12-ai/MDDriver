from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from threading import Lock
from time import monotonic, sleep

from .config import (
    CONTROL_ADDRESS,
    OUTPUT_INT_BASE,
    STATUS_ADDRESS,
    STATUS_REGISTER_COUNT,
    RobotConfig,
    WriteItem,
    is_route_value,
)
from .modbus import ModbusClient, ModbusError, ModbusResponseError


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


class StartRejected(Exception):
    """The current feedback does not support proceeding with startup."""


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
            reused = client is not None and client.connected
            previous_unit_id = client.unit_id if reused else selected.unit_id
            if not reused:
                client = self._client()
                client.unit_id = selected.unit_id
                self._session = client
                client.__enter__()
            else:
                client.unit_id = selected.unit_id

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
    def _using_client(self) -> Iterator[ModbusClient]:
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
                    target = (
                        f"{item.value_type} {item.io_index}（{item.io_name}，HR {item.address}–{item.address + 1}）"
                        if item.io_name is not None
                        else f"{item.value_type} 地址 HR {item.address}–{item.address + 1}"
                    )
                    return f"路由 {target} 与工程 ID 或握手控制字冲突"
            else:
                bit_index = item.bit_input_index
                if bit_index is not None and bit_index in reserved_bits:
                    return (
                        f"路由 bool {bit_index}（BitIn{bit_index}，线圈 {item.address}）"
                        "与启动握手控制位冲突"
                    )
        return None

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
                try:
                    status_dict = asdict(self._read(client))
                except ModbusError:
                    pass
            addr_text = (
                f"线圈 {item.address}"
                if item.value_type == "bool"
                else f"HR {item.address}–{item.address + 1}"
            )
            target_text = (
                f"{item.value_type} {item.io_index}（{item.io_name} · {addr_text}）"
                if item.io_name is not None
                else addr_text
            )
            value_text = (
                ("True (1)" if item.value else "False (0)")
                if item.value_type == "bool"
                else str(item.value)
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
                "message": f"已通过 {function} 向 {target_text} 写入 {value_text}。",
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
        status = None
        control_words: dict[int, int] = {}
        register_writes = []
        started_at = monotonic()
        start_attempted = False

        def read() -> RobotStatus:
            nonlocal status
            status = self._read(client)
            return status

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
                "控制结果未确认。请现场核对机器人及控制输入后再重新启动服务。"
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

                    set_bit(inputs.validate, True)
                    wait_for(
                        "工程 ID 回读",
                        lambda state: state.plan_id == config.plan_id,
                        motor=True,
                    )
                    set_bit(inputs.validate, False)
                    complete_step()

                    verified = read()
                    _check_status(verified, motor=True)
                    if verified.plan_id != config.plan_id:
                        raise StartRejected("确认后的工程 ID 已变化")
                    set_bit(inputs.allow_move, True)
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
