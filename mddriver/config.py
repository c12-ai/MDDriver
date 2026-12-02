import tomllib
from dataclasses import asdict, dataclass, fields
from ipaddress import ip_address
from pathlib import Path

CONTROL_ADDRESS = 4
INPUT_INT_BASE = 20
INPUT_INT_COUNT = 16
STATUS_ADDRESS = 202
OUTPUT_INT_BASE = 218
STATUS_REGISTER_COUNT = OUTPUT_INT_BASE - STATUS_ADDRESS + 2
INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1


@dataclass(frozen=True)
class Inputs:
    start: int = 0
    allow_move: int = 2
    validate: int = 3
    motor_on: int = 4
    clear_error: int | None = 6


@dataclass(frozen=True)
class Outputs:
    safety_ok: int = 0
    remote: int = 1
    request: int = 2
    running: int = 3
    paused: int = 4
    fault: int = 5
    motor: int = 6


@dataclass(frozen=True)
class RobotConfig:
    host: str = "127.0.0.1"
    port: int = 502
    unit_id: int = 1
    plan_id: int = 1
    route_index: int = 3
    io_timeout: float = 1.0
    step_timeout: float = 6.0
    poll_interval: float = 0.08
    inputs: Inputs = Inputs()
    outputs: Outputs = Outputs()
    exclusive_control_word: bool = False

    def __post_init__(self) -> None:
        if type(self.exclusive_control_word) is not bool:
            raise ValueError("exclusive_control_word 必须是布尔值")

    @property
    def input_int_base(self) -> int:
        return INPUT_INT_BASE

    @property
    def route_address(self) -> int:
        return INPUT_INT_BASE + 2 * self.route_index

    @property
    def control_addresses(self) -> tuple[int, ...]:
        return tuple(
            sorted({
                CONTROL_ADDRESS + bit // 16
                for bit in asdict(self.inputs).values()
                if bit is not None
            })
        )

    @property
    def control_blocked_reason(self) -> str | None:
        if self.inputs.clear_error is None:
            return "请按现场映射填写「清除错误」的 BitIn 位号后再启动。"
        if not self.exclusive_control_word:
            return "启动需要独占所用控制寄存器，并允许其中未绑定的位写 0。"
        return None

    @property
    def endpoint(self) -> str:
        return f"{self.host}:{self.port} · Unit {self.unit_id}"


def _int_between(value: object, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def is_route_value(value: object) -> bool:
    return _int_between(value, INT32_MIN, INT32_MAX)


def _parse_bits(data: dict, bit_type: type[Inputs] | type[Outputs], name: str):
    names = {field.name for field in fields(bit_type)}
    table = data.get(name)
    if bit_type is Inputs and isinstance(table, dict) and "clear_error" not in table:
        defaults = asdict(Inputs())
        default_clear = defaults.pop("clear_error")
        # An older custom mapping gives no evidence about its fault-reset input.
        table = {**table, "clear_error": default_clear if table == defaults else None}
    if not isinstance(table, dict) or table.keys() != names:
        raise ValueError(f"[{name}] 必须填写：{', '.join(sorted(names))}")
    values = [
        value
        for key, value in table.items()
        if not (bit_type is Inputs and key == "clear_error" and value is None)
    ]
    if not all(_int_between(value, 0, 255) for value in values):
        raise ValueError(f"[{name}] 位号必须是 0–255 的整数")
    if len(set(values)) != len(values):
        raise ValueError(f"[{name}] 位号不能重复")
    return bit_type(**table)


def _parse_robot_settings(data: dict, base: RobotConfig | None = None) -> dict:
    fallback = base or RobotConfig()
    if "input_int_base" in data and data["input_int_base"] != INPUT_INT_BASE:
        raise ValueError(f"整数写入起始地址固定为 HR {INPUT_INT_BASE}（v2.0.0），无需单独设置")
    exclusive = data.get("exclusive_control_word", fallback.exclusive_control_word)
    if type(exclusive) is not bool:
        raise ValueError("exclusive_control_word 必须是布尔值")
    values: dict = {"exclusive_control_word": exclusive}
    for name, label, minimum, maximum in (
        ("unit_id", "Unit ID", 1, 255),
        ("plan_id", "方案 ID", 1, INT32_MAX),
        ("route_index", "路由变量编号", 2, INPUT_INT_COUNT - 1),
    ):
        value = data.get(name, getattr(fallback, name))
        if not _int_between(value, minimum, maximum):
            raise ValueError(f"{label}必须填写 {minimum}–{maximum} 的整数")
        values[name] = value
    if "inputs" in data:
        values["inputs"] = _parse_bits(data, Inputs, "inputs")
    else:
        values["inputs"] = fallback.inputs
    if "outputs" in data:
        values["outputs"] = _parse_bits(data, Outputs, "outputs")
    else:
        values["outputs"] = fallback.outputs
    return values


def _connection_fields(
    data: dict, base: RobotConfig | None = None, *, require_all: bool = False
) -> dict:
    host = data.get("host")
    try:
        address = ip_address(host.strip()) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or address.version != 4:
        raise ValueError("请填写有效的机器人 IPv4 地址")
    default_port = None if require_all else (base.port if base is not None else 502)
    port = data.get("port", default_port)
    if not _int_between(port, 1, 65535):
        raise ValueError("Modbus TCP 端口必须填写 1–65535 的整数")
    if require_all:
        for name, label, minimum, maximum in (
            ("unit_id", "Unit ID", 1, 255),
            ("plan_id", "方案 ID", 1, INT32_MAX),
            ("route_index", "路由变量编号", 2, INPUT_INT_COUNT - 1),
        ):
            if name not in data or not _int_between(data[name], minimum, maximum):
                raise ValueError(f"{label}必须填写 {minimum}–{maximum} 的整数")
    values = {"host": str(address), "port": port}
    values.update(_parse_robot_settings(data, base))
    return values


def parse_robot_connection(
    data: dict, base: RobotConfig | None = None
) -> RobotConfig:
    values = _connection_fields(data, base)
    if base is not None:
        values["io_timeout"] = base.io_timeout
        values["step_timeout"] = base.step_timeout
        values["poll_interval"] = base.poll_interval
    return RobotConfig(**values)


def parse_robot_settings(data: dict, current: RobotConfig) -> RobotConfig:
    if "host" in data and str(data["host"]).strip() != current.host:
        raise ValueError("请先断开连接再修改机器人 IP")
    if "port" in data and data["port"] != current.port:
        raise ValueError("请先断开连接再修改机器人端口")
    values = _parse_robot_settings(data, current)
    return RobotConfig(
        host=current.host,
        port=current.port,
        io_timeout=current.io_timeout,
        step_timeout=current.step_timeout,
        poll_interval=current.poll_interval,
        **values,
    )


def load_robot_config(path: Path) -> RobotConfig:
    with path.open("rb") as file:
        data = tomllib.load(file)
    allowed = {
        "host",
        "port",
        "unit_id",
        "plan_id",
        "route_index",
        "input_int_base",
        "exclusive_control_word",
        "io_timeout",
        "step_timeout",
        "poll_interval",
        "inputs",
        "outputs",
    }
    if data.keys() - allowed:
        raise ValueError(f"未知配置项：{', '.join(sorted(data.keys() - allowed))}")
    connection = _connection_fields(data, require_all=True)
    extra = {}
    for name, minimum, maximum in (
        ("io_timeout", 0.05, 10),
        ("step_timeout", 0.1, 60),
        ("poll_interval", 0.01, 1),
    ):
        if name in data:
            if type(data[name]) not in (int, float) or not minimum <= data[name] <= maximum:
                raise ValueError(f"{name} 必须是 {minimum}–{maximum} 秒")
            extra[name] = data[name]
    return RobotConfig(
        **(
            connection
            | extra
            | {
                "inputs": _parse_bits(data, Inputs, "inputs"),
                "outputs": _parse_bits(data, Outputs, "outputs"),
            }
        )
    )
