import math
import struct
import tomllib
from dataclasses import asdict, dataclass, fields
from ipaddress import ip_address
from pathlib import Path
from typing import Any, TypeGuard, cast

CONTROL_ADDRESS = 4
INPUT_BIT_COIL_BASE = 64
INPUT_BIT_COUNT = 256
INPUT_INT_BASE = 20
INPUT_INT_COUNT = 16
INPUT_FLOAT_BASE = 52
INPUT_FLOAT_COUNT = 32
STATUS_ADDRESS = 202
OUTPUT_INT_BASE = 218
STATUS_REGISTER_COUNT = OUTPUT_INT_BASE - STATUS_ADDRESS + 2
INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1
FLOAT32_MAX = 3.4028234663852886e38

# Camera handshake. BitOut21/22/23 (HR 203, inside the existing FC03 read) tell the service the robot is
# in position for that camera. BitIn20/21 (HR 5, FC05 coils 84/85) are one-shot replies that always fall
# back to 0.
VISION_TRIGGER_BITS = {21: "left", 22: "Head", 23: "right"}
VISION_BUTTON_PRESSED_BIT = 30  # BitOut30 (HR 203 bit 14): the robot has pressed the button
VISION_CONTINUE_BIT = 20
VISION_RETRY_BUTTON_BIT = 21
VISION_DEFAULT_PULSE_SECONDS = 0.8


@dataclass(frozen=True)
class Inputs:
    start: int = 0
    allow_move: int = 2
    validate: int = 3
    motor_on: int = 4
    clear_error: int | None = 6
    pause: int | None = None
    stop: int | None = None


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
    host: str = "192.168.0.144"
    port: int = 502
    unit_id: int = 1
    plan_id: int = 1
    route_index: int = 3
    io_timeout: float = 1.0
    step_timeout: float = 6.0
    poll_interval: float = 0.08
    inputs: Inputs = Inputs()
    outputs: Outputs = Outputs()
    exclusive_control_word: bool = True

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


def _int_between(value: object, minimum: int, maximum: int) -> TypeGuard[int]:
    return type(value) is int and minimum <= value <= maximum


def _is_real_number(value: object) -> TypeGuard[int | float]:
    return type(value) is int or type(value) is float


def is_route_value(value: object) -> TypeGuard[int]:
    return _int_between(value, INT32_MIN, INT32_MAX)


@dataclass(frozen=True)
class WriteItem:
    value_type: str
    address: int
    value: int | bool | float
    label: str = ""

    def to_words(self) -> tuple[int, ...]:
        if self.value_type == "int":
            val = int(self.value)
            return val & 0xFFFF, (val >> 16) & 0xFFFF
        if self.value_type == "float":
            return struct.unpack("<HH", struct.pack("<f", float(self.value)))
        return (1 if self.value else 0,)

    @property
    def bit_input_index(self) -> int | None:
        if (
            self.value_type == "bool"
            and INPUT_BIT_COIL_BASE <= self.address < INPUT_BIT_COIL_BASE + INPUT_BIT_COUNT
        ):
            return self.address - INPUT_BIT_COIL_BASE
        return None

    @property
    def io_index(self) -> int | None:
        if self.value_type == "bool":
            return self.bit_input_index
        if self.value_type == "int":
            offset = self.address - INPUT_INT_BASE
            if 0 <= offset < 2 * INPUT_INT_COUNT and offset % 2 == 0:
                return offset // 2
            return None
        offset = self.address - INPUT_FLOAT_BASE
        if 0 <= offset < 2 * INPUT_FLOAT_COUNT and offset % 2 == 0:
            return offset // 2
        return None

    @property
    def io_name(self) -> str | None:
        index = self.io_index
        if index is None:
            return None
        if self.value_type == "int":
            return f"IntIn{index}"
        if self.value_type == "float":
            return f"FloatIn{index}"
        return f"BitIn{index}"


def io_index_to_address(value_type: str, index: object) -> int:
    if value_type == "int":
        if not _int_between(index, 0, INPUT_INT_COUNT - 1):
            raise ValueError(f"int 编号（IntIn）必须填写 0–{INPUT_INT_COUNT - 1} 的整数")
        return INPUT_INT_BASE + 2 * index
    if value_type == "float":
        if not _int_between(index, 0, INPUT_FLOAT_COUNT - 1):
            raise ValueError(f"float 编号（FloatIn）必须填写 0–{INPUT_FLOAT_COUNT - 1} 的整数")
        return INPUT_FLOAT_BASE + 2 * index
    if value_type == "bool":
        if not _int_between(index, 0, INPUT_BIT_COUNT - 1):
            raise ValueError(f"bool 编号（BitIn）必须填写 0–{INPUT_BIT_COUNT - 1} 的整数")
        return INPUT_BIT_COIL_BASE + index
    raise ValueError("数据类型仅支持 int、bool 或 float")


def parse_write_item(data: object) -> WriteItem:
    if not isinstance(data, dict):
        raise ValueError("写入项必须是对象")
    data = cast(dict[str, object], data)
    value_type = data.get("type")
    if not isinstance(value_type, str) or value_type not in ("int", "bool", "float"):
        raise ValueError("数据类型仅支持 int、bool 或 float")

    has_index = "index" in data and data["index"] is not None
    has_address = "address" in data and data["address"] is not None
    if has_index:
        address = io_index_to_address(value_type, data["index"])
        if has_address and data["address"] != address:
            raise ValueError("通道编号与 Modbus 地址不一致")
    elif has_address:
        address = data["address"]
        max_address = 0xFFFF if value_type == "bool" else 0xFFFE
        if not _int_between(address, 0, max_address):
            addr_label = "线圈地址" if value_type == "bool" else "保持寄存器起始地址"
            raise ValueError(f"{addr_label}必须填写 0–{max_address} 的整数")
    else:
        raise ValueError("请填写通道编号（index）或 Modbus 地址（address）")

    raw_value = data.get("value")
    if value_type == "int":
        if not is_route_value(raw_value):
            raise ValueError("int 值必须是有符号 32 位整数（−2147483648 至 2147483647）")
        parsed_value: int | bool | float = raw_value
    elif value_type == "bool":
        if type(raw_value) is not bool:
            raise ValueError("bool 值必须是布尔值（true / false）")
        parsed_value = raw_value
    else:
        if (
            not _is_real_number(raw_value)
            or not math.isfinite(float(raw_value))
            or abs(float(raw_value)) > FLOAT32_MAX
        ):
            raise ValueError("float 值必须是有限的 32 位浮点数")
        parsed_value = float(raw_value)

    raw_label = data.get("label", "")
    if not isinstance(raw_label, str):
        raise ValueError("备注名称必须是字符串")
    label = raw_label.strip()
    if len(label) > 40:
        raise ValueError("备注名称不能超过 40 个字符")
    return WriteItem(
        value_type=value_type,
        address=address,
        value=parsed_value,
        label=label,
    )


def parse_route_items(raw: object) -> tuple[WriteItem, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("请至少填写一条路由值")
    if len(raw) > 32:
        raise ValueError("单次启动最多支持 32 条路由值")
    return tuple(parse_write_item(item) for item in raw)


def _parse_bits(
    data: dict, bit_type: type[Inputs] | type[Outputs], name: str, base: Inputs | None = None
):
    names = {field.name for field in fields(bit_type)}
    table = data.get(name)
    optional = {"clear_error", "pause", "stop"} if bit_type is Inputs else set()
    if bit_type is Inputs and isinstance(table, dict):
        defaults = {key: value for key, value in asdict(Inputs()).items() if key not in optional}
        # An older custom mapping gives no evidence about its fault-reset input.
        clear_error = Inputs().clear_error if {k: v for k, v in table.items() if k not in optional} == defaults else None
        bindings = base or Inputs()
        table = {"clear_error": clear_error, "pause": bindings.pause, "stop": bindings.stop, **table}
    if not isinstance(table, dict) or table.keys() != names:
        raise ValueError(f"[{name}] 必须填写：{', '.join(sorted(names))}")
    values = [
        value
        for key, value in table.items()
        if not (key in optional and value is None)
    ]
    if not all(_int_between(value, 0, 255) for value in values):
        raise ValueError(f"[{name}] 位号必须是 0–255 的整数")
    if len(set(values)) != len(values):
        raise ValueError(f"[{name}] 位号不能重复")
    validated: dict[str, int] = {
        key: value for key, value in table.items() if _int_between(value, 0, 255)
    }
    if bit_type is Inputs:
        return Inputs(
            start=validated["start"],
            allow_move=validated["allow_move"],
            validate=validated["validate"],
            motor_on=validated["motor_on"],
            clear_error=validated.get("clear_error"),
            pause=validated.get("pause"),
            stop=validated.get("stop"),
        )
    return Outputs(
        safety_ok=validated["safety_ok"],
        remote=validated["remote"],
        request=validated["request"],
        running=validated["running"],
        paused=validated["paused"],
        fault=validated["fault"],
        motor=validated["motor"],
    )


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
        values["inputs"] = _parse_bits(data, Inputs, "inputs", fallback.inputs)
    else:
        values["inputs"] = fallback.inputs
    if "outputs" in data:
        values["outputs"] = _parse_bits(data, Outputs, "outputs")
    else:
        values["outputs"] = fallback.outputs
    if "exclusive_control_word" not in data:
        # A different station or set of control words needs separate confirmation.
        selected = RobotConfig(**values)
        if selected.unit_id != fallback.unit_id or selected.control_addresses != fallback.control_addresses:
            values["exclusive_control_word"] = False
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
    known = base or RobotConfig()
    values.update(_parse_robot_settings(data, known))
    if "exclusive_control_word" not in data and (str(address), port) != (known.host, known.port):
        values["exclusive_control_word"] = False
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
    extra: dict[str, Any] = {}
    for name, minimum, maximum in (
        ("io_timeout", 0.05, 10),
        ("step_timeout", 0.1, 60),
        ("poll_interval", 0.01, 1),
    ):
        if name in data:
            raw_timeout = data[name]
            if not _is_real_number(raw_timeout) or not minimum <= raw_timeout <= maximum:
                raise ValueError(f"{name} 必须是 {minimum}–{maximum} 秒")
            extra[name] = raw_timeout
    merged: dict[str, Any] = {
        **connection,
        **extra,
        "inputs": _parse_bits(data, Inputs, "inputs"),
        "outputs": _parse_bits(data, Outputs, "outputs"),
    }
    return RobotConfig(**merged)
