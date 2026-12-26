"""E350 basic model, 16 task slots. Blocking Modbus operations run off the HTTP threads."""

import ipaddress
import re
import secrets
import socket
import struct
import threading
import time
from typing import TypedDict, Unpack

from . import events, parameters
from .telemetry import DOUBLE_WORDS, ExceptionResponse, check_span, holding, receive, task as decode_result

MODE, DI, DO, FAULT, RPM = 0x2002, 0x2098, 0x20F2, 0x20F4, 0x20E6
TORQUE, SPEED, COUNT = 0xE12C, 0xE15E, 0x20D7
FIRST_SPEED, THIRD_SPEED = 0xE154, 0xE168
OFF, FORWARD, REVERSE = 0x8000, 0x8001, 0x8002
LEASE = 2.0
ACTIONS = {"tighten": 1, "loosen": 2, "free": 8, "pickup": 8}
WRITES = {*ACTIONS, "switch", "switch_io", "configure", "reset", "factory"}


def check_pickup(body, limits):
    speed, limit, duration = (body.get(key) for key in ("speed", "limit", "duration_ms"))
    if type(speed) is not int or not 0 < abs(speed) <= limits["rpm"]:
        raise ValueError("认帽转速不能为零或超过本站限速")
    if type(limit) is not int or not 0 < limit <= limits["maximum"]:
        raise ValueError("认帽扭矩上限必须大于零且不超过本站上限")
    if type(duration) is not int or not 100 <= duration <= 5000:
        raise ValueError("认帽时长应为 100–5000 ms")


def check_entry(body):
    entry = body["entry"]
    if (
        not isinstance(entry, dict)
        or set(entry) != {"speed", "angle", "limit"}
        or any(type(v) is not int for v in entry.values())
    ):
        raise ValueError("请填写入牙速度、角度和扭矩上限")
    if not 0 < entry["speed"] <= body["speed"]:
        raise ValueError("入牙速度须为正数且不高于旋入速度")
    if not 0 < entry["angle"] < body["angle"]:
        raise ValueError("入牙角度须大于零且小于目标角度")
    if not 0 < entry["limit"] <= body["torque"]:
        raise ValueError("入牙扭矩上限须为正数且不高于目标扭矩")


def policy(unit, minimum, maximum, rpm, device, allowed):
    def scaled(value):
        if not re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,3})?", value):
            raise ValueError("扭矩请输入 N·m，最多三位小数")
        whole, _, part = value.partition(".")
        return int(whole) * 1000 + int(part.ljust(3, "0"))

    low, high = scaled(minimum), scaled(maximum)
    if not (1 <= low <= high <= 65535 and 1 <= int(unit) <= 127 and 1 <= int(rpm) <= 2000):
        raise ValueError("请核对站号、扭矩范围和最高转速")
    if allowed == "private" or ipaddress.IPv4Network(allowed).prefixlen != 32:
        raise ValueError("真机控制需指定单台操作电脑 IPv4 地址")
    return {"unit": int(unit), "minimum": low, "maximum": high, "rpm": int(rpm), "device": device, "allowed": allowed}


class Link:
    def __init__(self, address, unit, timeout, connect_timeout=None):
        self.connect_timeout = connect_timeout or timeout
        self.address, self.unit, self.timeout = address, unit, timeout
        self.sock = None
        self.tx = 0
        self.pending_readback = set()

    def connect(self):
        if self.sock is None:
            self.sock = socket.create_connection(self.address, timeout=self.connect_timeout)
            self.sock.settimeout(self.timeout)
        self.tx = (self.tx + 1) & 65535
        return self.sock

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def read(self, register, count=1):
        try:
            sock = self.connect()
            data = holding(sock, self.tx, self.unit, register, count)
        except ExceptionResponse as exc:
            events.emit("read_error", register=f"0x{register:04X}", unit=self.unit, error=str(exc))
            raise ValueError(f"无法读取 0x{register:04X} · {exc}") from exc
        except OSError as exc:
            events.emit("read_error", register=f"0x{register:04X}", unit=self.unit, error=type(exc).__name__)
            raise
        if register in self.pending_readback:
            self.pending_readback.discard(register)
            events.emit("readback", register=f"0x{register:04X}", value=int.from_bytes(data, "big"))
        return data

    def value(self, register, count=1, signed=False):
        return int.from_bytes(self.read(register, count), "big", signed=signed)

    def write(self, register, value):
        self._write(register, value, 6)

    def write_pair(self, register, value):
        """FC16, one atomic high-word-first 32-bit field. Never retry after an ambiguous echo."""
        self._write(register, value, 16)

    def _write(self, register, value, fc):
        check_span(register, 1 if fc == 6 else 2)
        if fc == 16 and register not in DOUBLE_WORDS:
            raise ValueError("未定义的 E350 双字地址")
        fields = {"unit": self.unit, "fc": fc, "register": f"0x{register:04X}", "value": value, "hex": f"0x{value:04X}"}
        phase = "connect"
        try:
            sock = self.connect()
            fields["tx"] = self.tx
            if fc == 6:
                frame = struct.pack(">HHHBBHH", self.tx, 0, 6, self.unit, 6, register, value)
            else:
                frame = struct.pack(">HHHBBHHBI", self.tx, 0, 11, self.unit, 16, register, 2, 4, value)
            phase = "send"
            sent_at = time.monotonic()
            sock.sendall(frame)
            events.emit("write_sent", **fields)
            phase = "echo"
            header = receive(sock, 7)
            if header == struct.pack(">HHHB", self.tx, 0, 3, self.unit):
                function, code = receive(sock, 2)
                if function == fc | 0x80:
                    fields["modbus_exception"] = code
                raise OSError(f"0x{register:04X} 写响应异常")
            if header != struct.pack(">HHHB", self.tx, 0, 6, self.unit) or receive(sock, 5) != frame[7:12]:
                raise OSError(f"0x{register:04X} 写响应异常")
        except OSError as exc:
            events.emit("write_error", phase=phase, error=type(exc).__name__, **fields)
            raise
        self.pending_readback.add(register)
        events.emit("write_ack", elapsed_ms=round((time.monotonic() - sent_at) * 1000), **fields)


class Cancelled(Exception):
    pass


class PickupReleased(Cancelled):
    """The robot lowered the pickup request while the session was still valid."""


class DriveState(TypedDict, total=False):
    """Live fields are populated as the controller reads the device."""

    task: int
    busy: bool
    uncertain: bool
    note: str
    status: str
    op: str
    source: str
    current: bool
    trace: str | None
    mode: int
    outputs: int
    aux: int
    first_speed: int
    third_speed: int
    free_speed: int
    free_limit: int
    rpm: int
    fault: int
    torque: int
    angle: int
    speed: int
    reverse: int
    reverse_angle: float
    reverse_limit: int
    duration: int
    tightening_type: int
    first_angle: int
    first_limit: int
    seat: int
    finish: int
    hold: int
    float_angle: int
    slip_angle: int
    start_ack_ms: int
    reverse_steps: list[list[int]]
    pickup_ok: bool
    result: dict[str, str | float | int] | None


class Controller:
    def __init__(self, limits, gate, prepare):
        self.limits, self.gate, self.prepare = limits, gate, prepare
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.confirmed = threading.Event()
        self.revision = secrets.randbits(48)
        self.ready_until = 0
        self.closing = False
        self.data: DriveState = {"task": 0, "busy": False, "uncertain": False, "note": "请先读取驱动器", "status": "未读取"}
        self.worker = None

    def state(self):
        with self.lock:
            return dict(
                self.data, limits=self.limits, revision=self.revision, ready=time.monotonic() < self.ready_until
            )

    def update(self, **fields: Unpack[DriveState]):
        with self.lock:
            self.data.update(fields)

    def submit(self, body):
        if not isinstance(body, dict):
            raise ValueError("请求无效")
        op = body.get("action")
        fields = {"action"} if op == "stop" else {"action", "revision"}
        if op == "tighten":
            fields.update(("torque", "speed"))
            t, s = body.get("torque"), body.get("speed")
            if (
                type(t) is not int
                or type(s) is not int
                or not self.limits["minimum"] <= t <= self.limits["maximum"]
                or not 1 <= s <= self.limits["rpm"]
            ):
                raise ValueError("扭矩或速度超出本站限制")
            if "angle" in body:
                fields.add("angle")
                if type(body["angle"]) is not int or not 1 <= body["angle"] <= 3600000:
                    raise ValueError("目标角度需为 0.1–360000.0°")
        if op == "pickup":
            if body.get("current") is not True:
                raise ValueError("认帽仅支持通信控制下的当前槽位")
            fields.update(("speed", "limit", "duration_ms"))
            check_pickup(body, self.limits)
        if op in ("inspect", "tighten", "pickup") and body.get("current") is True:
            fields.add("current")
            if "task" in body:
                raise ValueError("通信直启使用当前槽位，不能另选任务")
            if op == "tighten":
                fields.add("angle")
                if "entry" in body:
                    if "angle" not in body:
                        raise ValueError("低速入牙需要目标角度")
                    check_entry(body)
                    fields.add("entry")
                if "cap_steps" in body:
                    if type(body["cap_steps"]) is not bool:
                        raise ValueError("请确认各步转速限制")
                    fields.add("cap_steps")
        if op in (*ACTIONS, "inspect", "configure") and "task" in body:
            fields.add("task")
            parameters.check_task(body["task"])
        if op == "free":
            fields.add("duration_ms")
            if type(body.get("duration_ms")) is not int or not 100 <= body["duration_ms"] <= 5000:
                raise ValueError("自由运行时长为 100–5000 ms")
        if op == "configure":
            fields.update(("group", "task", "values", "before", "confirmed"))
        if op in ("reset", "factory", "switch_io"):
            fields.add("confirm")
            if body.get("confirm") != {"reset": "RESET", "factory": "RESTORE FACTORY", "switch_io": "IO"}[op]:
                raise ValueError("请确认操作")
        if set(body) != fields or not isinstance(op, str) or op not in (*WRITES, "inspect", "stop", "pulse"):
            raise ValueError("不支持的调试操作")
        if op == "configure":
            parameters.validate(body, self.limits)
        with self.lock:
            if self.closing:
                raise ValueError("控制服务正在退出")
            if op != "stop" and body["revision"] != self.revision:
                raise ValueError("调试状态已变化，请重新读取")
            if op == "pulse":
                if self.data.get("source") == "robot":
                    raise ValueError("机器人握手不接受网页心跳")
                if self.data["busy"] and time.monotonic() < self.expiry:
                    self.expiry = time.monotonic() + LEASE
                    if not self.confirmed.is_set():
                        events.emit("first_heartbeat", trace=self.data.get("trace"), action=self.data["op"])
                    self.confirmed.set()
                elif self.data["busy"]:
                    events.emit("late_heartbeat", trace=self.data.get("trace"))
                return
            if op == "stop" and self.data["busy"]:
                events.emit("stop_requested", active_trace=self.data.get("trace"))
                self.cancel.set()
                self.data.update(note="正在中断并核对停机状态")
                return
            if body.get("current") and op in ("tighten", "pickup"):
                if not self.data.get("current") or self.data.get("mode") != 1:
                    raise ValueError("请重新读取当前控制方式和参数")
            elif op in ACTIONS and body.get("task", 0) != self.data["task"]:
                raise ValueError("任务号已变化，请重新读取")
            if op in WRITES and (
                self.data["uncertain"]
                or (op not in ("reset", "factory", "configure") and self.ready_until <= time.monotonic())
            ):
                raise ValueError("须先读取驱动器并确认状态，未知状态请先停止")
            if not self.gate.acquire(blocking=False):
                raise ValueError("电批操作中，调试指令未下发")
            if op == "inspect":
                self.data = {
                    "task": body.get("task", 0),
                    "current": body.get("current", False),
                    "uncertain": self.data["uncertain"],
                }
            self.revision += 1
            self.ready_until = 0
            self.expiry = time.monotonic() + LEASE
            self.cancel.clear()
            self.confirmed.clear()
            trace = events.trace.get() or secrets.token_hex(8)
            self.data.update(
                busy=True,
                status="处理中",
                note="正在检查通信",
                result=None,
                op=op,
                source="manual",
                trace=trace,
                pickup_ok=False,
            )
            self.worker = threading.Thread(target=self._manual_run, args=(op, body, trace), daemon=False)
            self.worker.start()

    def _manual_run(self, op, body, trace):
        with events.operation(trace):
            self.run(op, body)

    def robot_action(self, op, targets, deadline, guard, *, owner=None):
        """Run on the handshake thread. No HTTP action or heartbeat can select this path."""
        with self.lock:
            if self.closing or self.data["uncertain"] or not self.gate.acquire(blocking=False):
                raise RuntimeError("电批占用或停机未确认")
            self.revision += 1
            self.ready_until = 0
            self.expiry = deadline
            self.cancel.clear()
            self.data = {
                "task": self.data["task"],
                "current": True,
                "busy": True,
                "uncertain": False,
                "source": "robot",
                "trace": events.trace.get(),
                "op": op,
                "pickup_ok": False,
                "status": "处理中",
                "note": "核对机器人请求和电批配方",
                "result": None,
            }
        self.run(op, {"current": True, **targets}, guard=guard, owner=owner)
        return self.state()

    def shutdown(self):
        with self.lock:
            self.closing = True
            if self.data["busy"] and self.data["op"] in WRITES:
                self.cancel.set()

    def check(self):
        if self.cancel.is_set() or time.monotonic() >= self.expiry:
            raise Cancelled()

    def idle(self, link, mode=None, *, allow_fault=False):
        actual = link.value(MODE)
        aux = link.value(DI)
        fault = link.value(FAULT)
        rpm = link.value(RPM, signed=True)
        do = link.value(DO)
        self.update(mode=actual, aux=aux, outputs=do, fault=fault, rpm=rpm)
        events.emit("interlock", mode=actual, aux=f"0x{aux:04X}", outputs=do, rpm=rpm, fault=fault)
        if actual not in (0, 1) or (mode is not None and actual != mode):
            raise ValueError("控制模式不匹配，请读取并确认 0x2002")
        if (aux != 0 and (aux & 0xFF0F) != OFF) or rpm or do & 1 or (not allow_fault and (do & 0x34 or fault)):
            raise ValueError("非空闲、故障或启动位未清除，请现场检查")

    def reg(self, address):
        return address + self.data["task"] * 100

    def reverse_profile(self, link):
        steps = []
        for offset in (0, 10):
            angle = link.value(self.reg(0xE17D + offset), 2)
            if offset and not angle:
                break
            steps.append(
                [
                    link.value(self.reg(0xE17C + offset), signed=True),
                    angle,
                    link.value(self.reg(0xE17F + offset)),
                    link.value(self.reg(0xE183 + offset)),
                ]
            )
        return steps

    def inspect(self, link):
        actual = link.value(MODE)
        if self.data["current"]:
            self.update(task=(link.value(DI) >> 4) & 15)
        steps = self.reverse_profile(link)
        self.update(
            mode=actual,
            aux=link.value(DI),
            rpm=link.value(RPM, signed=True),
            outputs=link.value(DO),
            fault=link.value(FAULT),
            angle=link.value(self.reg(0xE13A), 2),
            torque=link.value(self.reg(TORQUE)),
            speed=link.value(self.reg(SPEED), signed=True),
            first_speed=link.value(self.reg(FIRST_SPEED), signed=True),
            third_speed=link.value(self.reg(THIRD_SPEED), signed=True),
            reverse=steps[0][0],
            reverse_angle=steps[0][1] / 10,
            reverse_limit=steps[0][2],
            reverse_steps=steps,
            free_speed=link.value(self.reg(0xE138), signed=True),
            free_limit=link.value(self.reg(0xE139)),
            duration=link.value(self.reg(0xE135)),
        )
        if actual not in (0, 1):
            raise ValueError("控制方式不是 I/O 或 RS485/232")
        if actual == 1:
            self.update(
                tightening_type=link.value(self.reg(0xE130)),
                first_angle=link.value(self.reg(0xE155), 2),
                first_limit=link.value(self.reg(0xE157)),
                seat=link.value(self.reg(0xE15F)),
                finish=link.value(self.reg(0xE169)),
                hold=link.value(self.reg(0xE12F)),
                float_angle=link.value(self.reg(0xE13C)),
                slip_angle=link.value(self.reg(0xE13D)),
            )
        events.emit(
            "inspected",
            **{
                key: self.data[key]
                for key in ("task", "torque", "angle", "speed", "first_speed", "third_speed", "duration")
            },
        )
        self.idle(link, actual)

    def switch(self, link, mode):
        self.idle(link, 1 - mode)
        if link.value(0x20F1) & 0x0B:
            raise ValueError("物理启动输入未释放，禁止切换控制方式")
        self.check()
        link.write(MODE, mode)
        if link.value(MODE) != mode:
            raise ValueError("通信模式切换未确认，未启动，请核对固件")
        self.update(mode=mode)

    def check_step_speeds(self, link, body, guard):
        # The basic speed is step 2. Some firmware leaves steps 1 and 3 unchanged.
        cap = body.get("cap_steps") is True and body.get("current") is True
        ceiling = body["speed"] if cap else self.limits["rpm"]
        steps = ((FIRST_SPEED, "第一步", 1), (THIRD_SPEED, "第三步", 0))
        for address, name, minimum in steps:
            self.check()
            register = self.reg(address)
            value = link.value(register, signed=True)
            events.emit("step_speed", step=name, rpm=value, limit=ceiling, cap=cap)
            if not minimum <= value <= 2000:
                raise ValueError(f"{name}转速 {value} rpm 无效，未启动")
            if value <= ceiling:
                continue
            if not cap:
                raise ValueError(f"{name}转速 {value} rpm 超过本站上限 {ceiling} rpm，未启动")
            if guard:
                guard()
            self.check()
            link.write(register, ceiling)
            actual = link.value(register, signed=True)
            if actual != ceiling:
                raise ValueError(f"{name}转速读回 {actual} rpm，与设定 {ceiling} rpm 不符，未启动")
        first = link.value(self.reg(FIRST_SPEED), signed=True)
        third = link.value(self.reg(THIRD_SPEED), signed=True)
        self.update(first_speed=first, third_speed=third)
        if not 1 <= first <= ceiling or not 0 <= third <= ceiling:
            raise ValueError(f"第一步 {first} rpm、第三步 {third} rpm，超出允许范围，未启动")

    def set_entry(self, link, body):
        # Basic target changes can recalculate these words. Apply entry last,
        # with the angle written atomically and only after the speed and limit.
        entry = body["entry"]
        fields = ((0xE157, "limit", 1), (FIRST_SPEED, "speed", 1), (0xE155, "angle", 2))
        for address, key, words in fields:
            self.check()
            register = self.reg(address)
            if link.value(register, words) != entry[key]:
                self.check()
                write = link.write_pair if words == 2 else link.write
                write(register, entry[key])
        for address, key, words in fields:
            self.check()
            if link.value(self.reg(address), words) != entry[key]:
                raise ValueError("入牙参数读回不符，未启动。请重新读取第一步参数")
        if link.value(self.reg(0xE169)) != body["torque"]:
            raise ValueError("第三步终拧扭矩与目标不符，未启动。请核对三步拧紧参数")
        self.update(first_angle=entry["angle"], first_limit=entry["limit"])
        events.emit("entry_verified", **entry)

    def setup(self, link, op, body, *, guard=None):
        if body.get("current") and (link.value(DI) >> 4) & 15 != self.data["task"]:
            raise ValueError("当前槽位已变化，请重新读取")
        self.idle(link, 1)
        if op == "pickup":
            check_pickup(body, self.limits)
            if link.value(0x20F1) & 0x0B:
                raise ValueError("物理启动输入未释放，无法认帽")
            # Free-rotation settings persist. Only write changed words, never on a held REQ.
            speed, limit = body["speed"], body["limit"]
            for reg, target in ((0xE139, limit), (0xE138, speed)):
                address = self.reg(reg)
                self.check()
                if link.value(address, signed=reg == 0xE138) != target:
                    if guard:
                        guard()
                    self.check()
                    link.write(address, target & 0xFFFF)
            if link.value(self.reg(0xE138), signed=True) != speed or link.value(self.reg(0xE139)) != limit:
                raise ValueError("认帽转速或扭矩限制读回不符，未启动")
            self.update(free_speed=speed, free_limit=limit)
            events.emit("pickup_verified", speed=speed, limit=limit, duration_ms=body["duration_ms"])
            return body["duration_ms"] / 1000
        if op == "tighten":
            if link.value(0x20F1) & 0x0B:
                raise ValueError("物理启动输入未释放")
            if (
                link.value(self.reg(0xE130)) != 1
                or ("angle" not in body and not 1 <= link.value(self.reg(0xE13A), 2) <= 3600000)
                or (
                    "angle" not in body
                    and not 1 <= link.value(self.reg(FIRST_SPEED), signed=True) <= self.limits["rpm"]
                )
            ):
                raise ValueError("请核对扭矩模式、目标角度及第一步速度")
            duration = link.value(self.reg(0xE135))
            if not 1 <= duration <= 30000:
                raise ValueError("驱动器最长持续时间需为 1–30000 ms")
            for register, key, words in ((TORQUE, "torque", 1), (SPEED, "speed", 1), (0xE13A, "angle", 2)):
                self.check()
                if key in body and link.value(self.reg(register), words) != body[key]:
                    if guard:
                        guard()
                    self.check()
                    write = link.write_pair if words == 2 else link.write
                    write(self.reg(register), body[key])
            # The controller may recalculate advanced steps when basic parameters change.
            if "entry" in body:
                self.set_entry(link, body)
            self.check_step_speeds(link, body, guard)
            if "angle" in body:
                if link.value(self.reg(0xE13A), 2) != body["angle"]:
                    raise ValueError("目标角度读回不符，未启动")
                self.update(angle=body["angle"])
            if link.value(self.reg(TORQUE)) != body["torque"] or link.value(self.reg(SPEED)) != body["speed"]:
                raise ValueError("参数读回不符，未启动，请重新核对两项参数")
            if not 1 <= link.value(self.reg(0xE157)) <= self.limits["maximum"] or any(
                link.value(self.reg(reg)) > self.limits["maximum"] for reg in (0xE15F, 0xE160, 0xE169, 0xE16A)
            ):
                raise ValueError("进阶扭矩超过本站限制或第一步扭矩限制为零，请核对驱动器配方")
            if link.value(0xE01A) and not 0 < abs(link.value(0xE017, signed=True)) <= self.limits["rpm"]:
                raise ValueError("原点回归速度超出本站限制")
            self.update(torque=body["torque"], speed=body["speed"])
            events.emit(
                "targets_verified",
                torque=body["torque"],
                angle=body.get("angle"),
                speed=body["speed"],
                first_speed=self.data["first_speed"],
                third_speed=self.data["third_speed"],
                duration_ms=duration,
            )
            return duration / 1000 + 0.5
        if op == "free":
            speed = link.value(self.reg(0xE138), signed=True)
            limit = link.value(self.reg(0xE139))
            if (speed, limit) != (self.data["free_speed"], self.data["free_limit"]) or not (
                0 < abs(speed) <= self.limits["rpm"] and 0 < limit <= self.limits["maximum"]
            ):
                raise ValueError("自由运行参数已变化或超限，请重新读取")
            return body["duration_ms"] / 1000
        steps = self.reverse_profile(link)
        if steps != self.data["reverse_steps"] or any(
            not (
                -self.limits["rpm"] <= speed < 0
                and 0 < angle <= 3600000
                and 0 < limit <= self.limits["maximum"]
                and wait <= 30000
            )
            for speed, angle, limit, wait in steps
        ):
            raise ValueError("拧松配方变化或超限，请核对各步负转速、角度、扭矩和等待时间")
        return 30

    def watch(self, link, op, deadline, initial, guard=None):
        seen = False
        rotating = False
        previous = None
        detect_by = time.monotonic() + 2
        low = not initial & 2
        wait_until = 0.0
        while True:
            self.check()
            if guard:
                try:
                    guard()
                except PickupReleased:
                    if op != "pickup" or not rotating or time.monotonic() >= deadline:
                        raise ValueError("认帽请求撤销时未确认转动或已超时") from None
                    return "机器人已撤销认帽请求"
                self.check()
            if time.monotonic() >= deadline:
                if op == "pickup":
                    if guard:
                        raise ValueError("认帽保持超时，已请求停止")
                    if not rotating:
                        raise ValueError("未检测到认帽转速")
                    return "手动认帽时间已到"
                if op == "free" and seen:
                    return "自由运行时间已到"
                raise ValueError("动作超时")
            do = link.value(DO)
            self.check()
            rpm = link.value(RPM, signed=True)
            self.update(outputs=do, rpm=rpm)
            self.check()
            fault = link.value(FAULT)
            self.update(fault=fault)
            feedback = (do, rpm != 0, fault)
            if feedback != previous:
                events.emit("feedback", outputs=do, rpm=rpm, fault=fault)
                previous = feedback
            if do & 0x34 or fault:
                raise ValueError("驱动器报告故障或锁付异常")
            if op == "pickup":
                if rotating and not rpm:
                    raise ValueError("认帽提前停转，请核对现场")
                rotating = bool(rpm)
            low |= not do & 2
            if op == "tighten" and low and do & 2:
                return "扭矩到达"
            if (
                op != "pickup"
                and seen
                and not do & 1
                and not rpm
                and not (op == "loosen" and len(self.data["reverse_steps"]) > 1 and time.monotonic() < wait_until)
            ):
                return "运行结束"
            if op == "loosen" and (do & 1 or rpm):
                wait_until = time.monotonic() + self.data["reverse_steps"][0][3] / 1000 + 0.15
            seen |= bool(do & 1 or rpm)
            if not seen and time.monotonic() >= detect_by:
                raise ValueError("未检测到本次运转或扭矩到达信号")
            self.cancel.wait(0.06)

    def release(self, link):
        # Always drop the request, including when the start reply was lost.
        off = OFF | (self.data["task"] << 4)
        link.write(DI, off)
        end = time.monotonic() + 1.5
        while True:
            aux = link.value(DI)
            do = link.value(DO)
            rpm = link.value(RPM, signed=True)
            self.update(outputs=do, rpm=rpm, aux=aux)
            if aux == off and not do & 1 and not rpm:
                events.emit("stopped", aux=f"0x{aux:04X}", outputs=do, rpm=rpm)
                return
            if time.monotonic() >= end:
                events.emit("stop_timeout", aux=f"0x{aux:04X}", outputs=do, rpm=rpm)
                raise OSError("停止未确认")
            time.sleep(0.06)

    def run(self, op, body, *, guard=None, owner=None):
        link = None
        attempt_id = secrets.token_hex(16) if op == "tighten" else None
        release = op == "stop"
        uncertain = self.data["uncertain"]
        status, note = "未启动", ""
        before = None
        task = self.data["task"]
        started = time.monotonic()
        phase = "prepare"
        events.emit(
            "accepted",
            action=op,
            source=self.data["source"],
            unit=self.limits["unit"],
            max_rpm=self.limits["rpm"],
            revision=self.revision,
            **{
                k: body[k]
                for k in ("torque", "angle", "speed", "limit", "cap_steps", "duration_ms", "current", "task")
                if k in body
            },
        )
        try:
            link, store, binding = self.prepare(op)
            # Require a heartbeat for this exact command before any parameter or start write.
            if op in WRITES and guard is None:
                phase = "wait_heartbeat"
                while not self.confirmed.wait(0.03):
                    self.check()
                self.check()
            phase = "preflight" if op in ACTIONS else op
            if op == "inspect":
                self.inspect(link)
                self.binding = binding
                status, note = "已读取", "请核对参数和现场状态"
            elif op == "stop":
                status, note = "停止", "操作员请求停止"
            elif op == "configure":
                self.idle(link)
                count = parameters.apply(link, body, self.limits, self.check)
                note = f"已写入并核对 {count} 项，请重新读取"
                if body["group"] == "system":
                    note += " · 地址或波特率更改须驱动器断电重启，并同步调整外部通信设置"
                status = "参数已核对"
            elif op in ("reset", "factory"):
                self.idle(link, allow_fault=True)
                if link.value(0x20F1) & 0x0B:
                    raise ValueError("请先释放物理启动输入")
                self.check()
                if op == "factory":
                    link.write(0x2004, 256)
                    status, note = "已发送恢复出厂指令", "请重新核对地址、通信模式、配方和安全限值"
                else:
                    link.write(0x2005, 1)
                    fault = link.value(FAULT)
                    self.update(fault=fault)
                    status, note = (
                        ("已复位", "请重新读取驱动器") if not fault else ("故障仍在", f"故障码 0x{fault:04X}")
                    )
            elif guard is None and binding != self.binding:
                raise ValueError("电批连接已变化，请重新读取")
            elif op in ("switch", "switch_io"):
                mode = 1 if op == "switch" else 0
                self.switch(link, mode)
                status, note = "已切换", "请重新读取驱动器"
            else:
                if guard:
                    guard()
                    task = (link.value(DI) >> 4) & 15
                    self.update(task=task)
                self.update(note="核对驱动器参数")
                duration = self.setup(link, op, body, guard=guard)
                if op == "tighten":
                    before = link.value(COUNT, 2)
                    events.emit("baseline", counter=before, task=task)
                    if store is not None and store.previous(self.limits["device"], link.unit) is None:
                        store.commit(self.limits["device"], link.unit, before, time.time_ns() // 1000000)
                self.idle(link, 1)
                if body.get("current") and (self.data["aux"] >> 4) & 15 != task:
                    raise ValueError("当前槽位已变化，未启动")
                if op in ("tighten", "pickup") and link.value(0x20F1) & 0x0B:
                    raise ValueError("物理启动输入未释放，未启动")
                if guard:
                    guard()
                self.check()
                phase = "start"
                release = True
                sent_at = time.monotonic()
                deadline = sent_at + duration
                link.write(DI, OFF | (task << 4) | ACTIONS[op])
                phase = "watch"
                ack_ms = round((time.monotonic() - sent_at) * 1000)
                self.update(start_ack_ms=ack_ms)
                if op in ("pickup", "free") and time.monotonic() >= deadline:
                    events.emit("no_sample", ack_ms=ack_ms, duration_ms=body["duration_ms"])
                    raise ValueError(f"启动应答耗时 {ack_ms} ms，已达设定时长 {body['duration_ms']} ms，未能采样转速")
                self.update(
                    status={"tighten": "拧紧中", "loosen": "拧松中", "free": "自由运行中", "pickup": "认帽中"}[op],
                    note="正在监测驱动器",
                )
                note = self.watch(link, op, deadline, self.data["outputs"], guard)
                status = "动作结束"
        except Cancelled:
            expired = time.monotonic() >= self.expiry
            events.emit("cancelled", phase=phase, stop=self.cancel.is_set(), expired=expired)
            status, note = "中断", "超时、停止或机器人请求中断" if guard else "已请求停止"
            if not guard and expired and not self.cancel.is_set():
                note = "未收到首次心跳，未下发" if phase == "wait_heartbeat" else "页面心跳已超时"
                if not release and phase != "wait_heartbeat":
                    note += "，未发送启动指令，参数可能已改变"
        except ValueError as exc:
            status, note = "已中断" if release else "未启动", str(exc)
            events.emit("blocked", phase=phase, reason=note)
        except Exception as exc:
            events.emit("failure", phase=phase, error=type(exc).__name__)
            status, note = "通信异常", "操作结果未确认，请检查驱动器及参数"
            if link:
                link.close()
        finally:
            try:
                if release:
                    phase = "stop"
                    uncertain = True
                    self.update(status="停止中", note=note)
                    if link is None:
                        raise OSError("未建立连接")
                    self.release(link)
                    uncertain = False
                    if self.cancel.is_set() or op == "stop":
                        status, note = "已停止", "已清除启动位，转速为零"
                    else:
                        note += " · 已清除启动位，转速为零"
                    if op == "pickup" and status == "动作结束":
                        fault = link.value(FAULT)
                        ok = not (fault or self.data["outputs"] & 0x34 or self.cancel.is_set())
                        self.update(pickup_ok=ok, fault=fault)
                        status = "认帽转动完成" if ok else "认帽异常"
                        events.emit("pickup_result", ok=ok, fault=fault)
                    if before is not None and status == "动作结束":
                        phase = "result"
                        status = "结果待核对"
                        after = link.value(COUNT, 2)
                        events.emit("counter", before=before, after=after)
                        if after == (before + 1) % 2**32:
                            payload = link.read(0x20C8, 6)
                            result = decode_result(payload)
                            verified = result["number"] == task and link.value(COUNT, 2) == after
                            events.emit("result", verified=verified, **result)
                            if verified:
                                if store is not None:
                                    phase = "record"
                                    store.commit(
                                        self.limits["device"],
                                        link.unit,
                                        (before + 1) % 2**32,
                                        time.time_ns() // 1000000,
                                        payload,
                                        source="robot" if guard else "manual",
                                        owner=owner,
                                        attempt_id=attempt_id,
                                    )
                                    events.emit("recorded", counter=after, unit=link.unit, attempt_id=attempt_id)
                                self.update(result=result)
                                status = "拧紧" + result["result"]
                elif guard:
                    # Even a rejected preflight may only yield DONE after a fresh idle check.
                    uncertain = True
                    if link is not None:
                        self.idle(link, allow_fault=True)
                        uncertain = False
                elif self.cancel.is_set():
                    status, note = "已中断", "请重新读取并核对现场状态"
                elif status == "已读取" and not uncertain:
                    self.ready_until = time.monotonic() + 60
            except Exception as exc:
                events.emit("cleanup_error", phase=phase, error=type(exc).__name__)
                if not uncertain:
                    status, note = "结果待核对", "停机已确认，无法读取本次结果"
            finally:
                if link:
                    link.close()
                if uncertain:
                    status, note = ("状态未知", "停止未确认！请立即现场检查并使用独立急停，排除故障后重新停止核对")
                if op == "configure" and status != "参数已核对":
                    status = "参数待核对"
                    note += " · 部分参数可能已生效，请整组重读，勿自动重试"
                with self.lock:
                    self.data.update(busy=False, status=status, note=note, uncertain=uncertain)
                    self.gate.release()
                events.emit(
                    "finished",
                    action=op,
                    status=status,
                    note=note,
                    uncertain=uncertain,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                )
