"""Typed E350 parameter map. The wire, snapshots and POST values use raw register integers."""

from dataclasses import asdict, dataclass

from .telemetry import ExceptionResponse

GROUPS = {
    "basic": "拧紧基本参数",
    "steps": "三步拧紧",
    "reverse": "两步拧松",
    "free": "自由运行",
    "calibration": "扭矩校准",
    "home": "原点回归",
    "system": "驱动器通信",
}
BAUD = [2400, 4800, 9600, 19200, 38400, 57600, 115200]
GLOBAL = {"calibration", "home", "system"}


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    register: int
    unit: str
    low: int
    high: int
    digits: int = 0
    words: int = 1
    readonly: bool = False

    def address(self, task):
        return self.register + (100 * task if self.register >= 0xE12C else 0)

    def unpack(self, raw):
        return int.from_bytes(raw, "big", signed=self.low < 0)

    def limits(self, policy):
        low, high = self.low, self.high
        if policy:
            if self.unit == "rpm":
                low, high = max(low, -policy["rpm"]), min(high, policy["rpm"])
            if self.unit == "N·m" and self.key != "offset":
                high = min(high, policy["maximum"])
                if self.key in {"torque", "finish"}:
                    low = max(low, policy["minimum"])
        return low, high


def speed(key, label, reg):
    return Field(key, label, reg, "rpm", -2000, 2000)


def torque(key, label, reg, low=0):
    return Field(key, label, reg, "N·m", low, 65535, 3)


def angle(key, label, reg, low=0):
    return Field(key, label, reg, "°", low, 3600000, 1, 2)


def delay(key, label, reg):
    return Field(key, label, reg, "ms", 0, 30000)


FIELDS = {
    "basic": (
        Field("type", "拧紧方式 · 1 为三步", 0xE130, "", 1, 1, readonly=True),
        torque("torque", "目标扭矩", 0xE12C, 1),
        speed("speed", "拧紧速度 · 第二步", 0xE15E),
        torque("threshold", "角度监控起始扭矩", 0xE132),
        angle("angle", "目标角度", 0xE13A, 1),
        Field("float", "浮锁判定角度", 0xE13C, "°", 0, 60000, 1),
        Field("slip", "滑牙判定角度", 0xE13D, "°", 0, 60000, 1),
        Field("hold", "扭矩保持时间", 0xE12F, "ms", 0, 2000),
        Field("duration", "最长持续时间", 0xE135, "ms", 1, 30000),
        torque("upper", "扭矩偏差上限", 0xE177),
        torque("lower", "扭矩偏差下限", 0xE179),
    ),
    "steps": (
        speed("first_speed", "第一步速度", 0xE154),
        angle("first_angle", "第一步角度", 0xE155),
        torque("first_limit", "第一步扭矩限制", 0xE157, 1),
        delay("first_wait", "第一步等待", 0xE15B),
        speed("speed", "第二步速度", 0xE15E),
        torque("seat", "贴合点扭矩", 0xE15F, 1),
        torque("second_limit", "第二步扭矩限制", 0xE160),
        delay("second_wait", "第二步等待", 0xE164),
        speed("third_speed", "第三步速度", 0xE168),
        torque("finish", "第三步目标扭矩", 0xE169, 1),
        torque("third_limit", "第三步扭矩限制", 0xE16A),
        delay("third_wait", "第三步等待", 0xE16E),
    ),
    "reverse": (
        speed("reverse", "第一步拧松速度", 0xE17C),
        angle("reverse_angle", "第一步拧松角度", 0xE17D),
        torque("reverse_limit", "第一步扭矩限制", 0xE17F),
        delay("reverse_wait", "第一步等待", 0xE183),
        speed("reverse2", "第二步拧松速度", 0xE186),
        angle("reverse_angle2", "第二步拧松角度", 0xE187),
        torque("reverse_limit2", "第二步扭矩限制", 0xE189),
        delay("reverse_wait2", "第二步等待", 0xE18D),
    ),
    "free": (speed("free_speed", "自由运行速度", 0xE138), torque("free_limit", "自由运行扭矩限制", 0xE139, 1)),
    "calibration": (
        Field("gain", "校准系数", 0xE007, "%", 500, 1000, 1),
        Field("offset", "校准偏置", 0xE008, "N·m", -32768, 32767, 3),
    ),
    "home": (
        Field("enabled", "原点回归", 0xE01A, "", 0, 1),
        speed("home_speed", "原点回归速度", 0xE017),
        Field("position", "原点偏移角度", 0xE01B, "°", 0, 3590, 1),
        Field("delay", "回归延时", 0xE01C, "ms", 50, 30000),
    ),
    "system": (
        Field("mode", "实时控制方式", 0x2002, "", 0, 1, readonly=True),
        Field("mode_config", "控制方式配置", 0xE002, "", 0, 1, readonly=True),
        Field("station", "控制器从站地址", 0xE064, "", 1, 127),
        Field("rs485", "RS485 波特率", 0xE065, "bps", 0, 6),
        Field("rs232", "RS232 波特率", 0xE06A, "bps", 0, 6),
    ),
}


def check_task(task):
    if type(task) is not int or not 0 <= task <= 15:
        raise ValueError("任务号必须为 0–15 的整数")
    return task


def schema(policy):
    result = []
    for key, fields in FIELDS.items():
        items = []
        for f in fields:
            low, high = f.limits(policy)
            items.append({**asdict(f), "low": low, "high": high})
        result.append({"id": key, "title": GROUPS[key], "global": key in GLOBAL, "fields": items})
    return {"groups": result, "baud": BAUD}


def snapshot(group, task, read):
    check_task(task)
    if group not in FIELDS:
        raise ValueError("未知参数组")
    values, errors = {}, {}
    for f in FIELDS[group]:
        try:
            values[f.key] = f.unpack(read(f.address(task), f.words))
        except ExceptionResponse as exc:
            errors[f.key] = str(exc)
    return {"task": task, "group": group, "values": values, "errors": errors}


def validate(body, policy):
    group = body["group"]
    check_task(body["task"])
    if not isinstance(group, str) or group not in FIELDS or body["confirmed"] is not True:
        raise ValueError("参数组或写入确认无效")
    before, values = body["before"], body["values"]
    if not isinstance(values, dict) or not values or not isinstance(before, dict) or values.keys() != before.keys():
        raise ValueError("请先读取待修改参数")
    allowed = {f.key: f for f in FIELDS[group] if not f.readonly}
    for key, value in values.items():
        if key not in allowed or type(value) is not int or type(before[key]) is not int:
            raise ValueError("请只提交允许修改的寄存器整数值")
        f = allowed[key]
        low, high = f.limits(policy)
        if not low <= value <= high or (key in {"first_speed", "speed"} and not value):
            raise ValueError(f"{f.label}超出范围或为零")
    return [f for f in FIELDS[group] if f.key in values]


def apply(link, body, policy, check):
    fields = validate(body, policy)
    task = body["task"]
    values = body["values"]
    changes = []
    for f in fields:
        check()
        current = link.value(f.address(task), f.words, signed=f.low < 0)
        if current != body["before"][f.key]:
            raise ValueError(f"{f.label}已变化，请重新读取")
        if current != values[f.key]:
            changes.append(f)
    if "seat" in values or "offset" in values:
        target = link.value(0xE12C + task * 100)
        if "seat" in values and not values["seat"] <= target <= values["seat"] * 10:
            raise ValueError("贴合点扭矩需为目标扭矩的 10%–100%")
        if "offset" in values and abs(values["offset"]) * 5 > target:
            raise ValueError("校准偏置不得超过当前任务目标扭矩的 ±20%")
    if body["group"] == "home":
        enabled = values.get("enabled") if "enabled" in values else link.value(0xE01A)
        rpm = values["home_speed"] if "home_speed" in values else link.value(0xE017, signed=True)
        if enabled and not 0 < abs(rpm) <= policy["rpm"]:
            raise ValueError("启用原点回归前请设置有效的回归速度")
        changes.sort(key=lambda f: f.key == "enabled" and bool(enabled))
    for f in changes:
        check()
        value = values[f.key]
        if f.words == 2:
            link.write_pair(f.address(task), value)
        else:
            link.write(f.address(task), value & 0xFFFF)
    for f in changes:
        check()
        if link.value(f.address(task), f.words, signed=f.low < 0) != values[f.key]:
            raise ValueError(f"{f.label}写入后读回不符，请核对整组参数")
    return len(changes)
