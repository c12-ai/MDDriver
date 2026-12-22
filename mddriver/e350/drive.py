"""E350 basic model, task 0 only. Blocking Modbus operations run off the HTTP threads."""

import ipaddress
import logging
import re
import secrets
import socket
import struct
import threading
import time

from .telemetry import ExceptionResponse, holding, receive, task

MODE, DI, DO, FAULT, RPM = 0x2002, 0x2098, 0x20F2, 0x20F4, 0x20E6
TORQUE, SPEED, COUNT = 0xE12C, 0xE15E, 0x20D7
OFF, FORWARD, REVERSE = 0x8000, 0x8001, 0x8002
LEASE = 2.0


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
    def __init__(self, address, unit, timeout):
        self.address, self.unit, self.timeout = address, unit, timeout
        self.sock = None
        self.tx = 0

    def connect(self):
        if self.sock is None:
            self.sock = socket.create_connection(self.address, timeout=self.timeout)
        self.tx = (self.tx + 1) & 65535
        return self.sock

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def read(self, register, count=1):
        sock = self.connect()
        try:
            return holding(sock, self.tx, self.unit, register, count)
        except ExceptionResponse as exc:
            raise ValueError(f"无法读取 0x{register:04X} · {exc}") from exc

    def value(self, register, count=1, signed=False):
        return int.from_bytes(self.read(register, count), "big", signed=signed)

    def write(self, register, value):
        sock = self.connect()
        frame = struct.pack(">HHHBBHH", self.tx, 0, 6, self.unit, 6, register, value)
        sock.sendall(frame)
        header = receive(sock, 7)
        if header != frame[:7] or receive(sock, 5) != frame[7:]:
            raise OSError(f"0x{register:04X} 写响应异常")


class Cancelled(Exception):
    pass


class Controller:
    def __init__(self, limits, gate, prepare):
        self.limits, self.gate, self.prepare = limits, gate, prepare
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.confirmed = threading.Event()
        self.revision = secrets.randbits(48)
        self.ready_until = 0
        self.closing = False
        self.data = {"busy": False, "uncertain": False, "note": "请先读取驱动器", "status": "未读取"}
        self.worker = None

    def state(self):
        with self.lock:
            return dict(
                self.data, limits=self.limits, revision=self.revision, ready=time.monotonic() < self.ready_until
            )

    def update(self, **fields):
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
        if set(body) != fields or op not in ("inspect", "switch", "tighten", "loosen", "stop", "pulse"):
            raise ValueError("不支持的调试操作")
        with self.lock:
            if self.closing:
                raise ValueError("控制服务正在退出")
            if op != "stop" and body["revision"] != self.revision:
                raise ValueError("调试状态已变化，请重新读取")
            if op == "pulse":
                if self.data["busy"] and time.monotonic() < self.expiry:
                    self.expiry = time.monotonic() + LEASE
                    self.confirmed.set()
                return
            if op == "stop" and self.data["busy"]:
                self.cancel.set()
                self.data.update(note="正在中断并核对停机状态")
                return
            if op not in ("inspect", "stop") and (self.ready_until <= time.monotonic() or self.data["uncertain"]):
                raise ValueError("须先读取驱动器并确认状态，未知状态请先停止")
            if not self.gate.acquire(blocking=False):
                raise ValueError("电批操作中，调试指令未下发")
            self.revision += 1
            self.ready_until = 0
            self.expiry = time.monotonic() + LEASE
            self.cancel.clear()
            self.confirmed.clear()
            self.data.update(busy=True, status="处理中", note="正在检查通信", result=None, op=op)
            self.worker = threading.Thread(target=self.run, args=(op, body), daemon=False)
            self.worker.start()

    def shutdown(self):
        with self.lock:
            self.closing = True
            if self.data["busy"] and self.data["op"] in ("tighten", "loosen", "switch"):
                self.cancel.set()

    def check(self):
        if self.cancel.is_set() or time.monotonic() >= self.expiry:
            raise Cancelled()

    def idle(self, link, mode):
        actual = link.value(MODE)
        aux = link.value(DI)
        fault = link.value(FAULT)
        rpm = link.value(RPM, signed=True)
        do = link.value(DO)
        self.update(mode=actual, aux=aux, outputs=do, fault=fault, rpm=rpm)
        if actual != mode:
            raise ValueError("控制模式不匹配，请读取并确认 0x2002")
        if aux != OFF or rpm or do & 0x35 or fault:
            raise ValueError("非空闲、故障或启动位未清除，请现场检查")

    def inspect(self, link):
        actual = link.value(MODE)
        self.update(
            mode=actual,
            aux=link.value(DI),
            rpm=link.value(RPM, signed=True),
            outputs=link.value(DO),
            fault=link.value(FAULT),
            torque=link.value(TORQUE),
            speed=link.value(SPEED, signed=True),
            reverse=link.value(0xE17C, signed=True),
            reverse_angle=link.value(0xE17D, 2) / 10,
            reverse_limit=link.value(0xE17F),
            duration=link.value(0xE135),
        )
        if actual not in (0, 1):
            raise ValueError("控制方式不是 I/O 或 RS485/232")
        self.idle(link, actual)

    def setup(self, link, op, body):
        self.idle(link, 1)
        if op == "tighten":
            if (
                link.value(0xE130) != 1
                or not link.value(0xE13A, 2)
                or not 1 <= link.value(0xE154, signed=True) <= self.limits["rpm"]
            ):
                raise ValueError("请核对任务 0 扭矩模式、目标角度及第一步速度")
            duration = link.value(0xE135)
            if not 1 <= duration <= 30000:
                raise ValueError("驱动器最长持续时间需为 1–30000 ms")
            for reg, key in ((TORQUE, "torque"), (SPEED, "speed")):
                if link.value(reg) != body[key]:
                    self.check()
                    link.write(reg, body[key])
            if link.value(TORQUE) != body["torque"] or link.value(SPEED) != body["speed"]:
                raise ValueError("参数读回不符，未启动，请重新核对两项参数")
            # The controller may recalculate advanced steps when basic parameters change.
            if (
                not 1 <= link.value(0xE154, signed=True) <= self.limits["rpm"]
                or not 0 <= link.value(0xE168, signed=True) <= self.limits["rpm"]
            ):
                raise ValueError("任务 0 进阶转速超出本站限制，请核对驱动器配方")
            self.update(torque=body["torque"], speed=body["speed"])
            return duration / 1000 + 0.5
        reverse = link.value(0xE17C, signed=True)
        angle = link.value(0xE17D, 2)
        limit = link.value(0xE17F)
        if not (-self.limits["rpm"] <= reverse < 0 and angle and 0 < limit <= self.limits["maximum"]) or link.value(
            0xE187, 2
        ):
            raise ValueError("仅支持已配置负转速、角度及扭矩限制的单步拧松，请检查任务 0")
        if (reverse, angle / 10, limit) != (
            self.data["reverse"],
            self.data["reverse_angle"],
            self.data["reverse_limit"],
        ):
            raise ValueError("拧松参数已变，请重新读取")
        return 30

    def watch(self, link, op, deadline, initial):
        seen = False
        detect_by = time.monotonic() + 2
        low = not initial & 2
        while True:
            self.check()
            if time.monotonic() >= deadline:
                raise ValueError("动作超时")
            do = link.value(DO)
            self.check()
            rpm = link.value(RPM, signed=True)
            self.update(outputs=do, rpm=rpm)
            self.check()
            fault = link.value(FAULT)
            self.update(fault=fault)
            if do & 0x34 or fault:
                raise ValueError("驱动器报告故障或锁付异常")
            low |= not do & 2
            if op == "tighten" and low and do & 2:
                return "扭矩到达"
            if seen and not do & 1 and not rpm:
                return "运行结束"
            seen |= bool(do & 1 or rpm)
            if not seen and time.monotonic() >= detect_by:
                raise ValueError("未检测到本次运转或扭矩到达信号")
            self.cancel.wait(0.06)

    def release(self, link):
        # Always drop the request, including when the start reply was lost.
        link.write(DI, OFF)
        end = time.monotonic() + 1.5
        while True:
            aux = link.value(DI)
            do = link.value(DO)
            rpm = link.value(RPM, signed=True)
            self.update(outputs=do, rpm=rpm, aux=aux)
            if aux == OFF and not do & 1 and not rpm:
                return
            if time.monotonic() >= end:
                raise OSError("停止未确认")
            time.sleep(0.06)

    def run(self, op, body):
        link = None
        release = op == "stop"
        uncertain = self.data["uncertain"]
        status, note = "未启动", ""
        before = None
        logging.info("E350 站号 %d · 任务 0 · %s", self.limits["unit"], op)
        try:
            link, store, binding = self.prepare(op)
            # Require a heartbeat for this exact command before any parameter or start write.
            if op in ("switch", "tighten", "loosen"):
                while not self.confirmed.wait(0.03):
                    self.check()
                self.check()
            if op == "inspect":
                self.inspect(link)
                self.binding = binding
                status, note = "已读取", "任务 0 · 请核对参数和现场状态"
            elif op == "stop":
                status, note = "停止", "操作员请求停止"
            elif binding != self.binding:
                raise ValueError("电批连接已变化，请重新读取")
            elif op == "switch":
                self.idle(link, 0)
                self.check()
                link.write(MODE, 1)
                if link.value(MODE) != 1:
                    raise ValueError("通信模式切换未确认")
                self.update(mode=1)
                status, note = "已切换", "请重新读取驱动器"
            else:
                self.update(note="检查任务 0 和驱动器参数")
                duration = self.setup(link, op, body)
                if op == "tighten":
                    before = link.value(COUNT, 2)
                    if store is not None and store.previous(self.limits["device"], link.unit) is None:
                        store.commit(self.limits["device"], link.unit, before, time.time_ns() // 1000000)
                self.idle(link, 1)
                self.check()
                release = True
                deadline = time.monotonic() + duration
                link.write(DI, FORWARD if op == "tighten" else REVERSE)
                self.update(status="拧紧中" if op == "tighten" else "拧松中", note="正在监测驱动器")
                note = self.watch(link, op, deadline, self.data["outputs"])
                status = "动作结束"
        except Cancelled:
            status, note = "中断", "停止请求或页面心跳中断"
        except ValueError as exc:
            status, note = "已中断" if release else "未启动", str(exc)
        except Exception:
            status, note = "通信异常", "操作结果未确认，请检查驱动器及参数"
            if link:
                link.close()
        finally:
            try:
                if release or self.cancel.is_set():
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
                    if before is not None and status == "动作结束":
                        status = "结果待核对"
                        if link.value(COUNT, 2) == (before + 1) % 2**32:
                            payload = link.read(0x20C8, 6)
                            result = task(payload)
                            if result["number"] == 0 and link.value(COUNT, 2) == (before + 1) % 2**32:
                                if store is not None:
                                    store.commit(
                                        self.limits["device"],
                                        link.unit,
                                        (before + 1) % 2**32,
                                        time.time_ns() // 1000000,
                                        payload,
                                    )
                                self.update(result=result)
                                status = "拧紧" + result["result"]
                elif status == "已读取" and not uncertain:
                    self.ready_until = time.monotonic() + 60
            except Exception:
                if not uncertain:
                    status, note = "结果待核对", "停机已确认，无法读取本次结果"
            finally:
                if link:
                    link.close()
                if uncertain:
                    status, note = ("状态未知", "停止未确认！请立即现场检查并使用独立急停，排除故障后重新停止核对")
                with self.lock:
                    self.data.update(busy=False, status=status, note=note, uncertain=uncertain)
                    self.gate.release()
                logging.info("E350 站号 %d · %s · %s · %s", self.limits["unit"], op, status, note)
