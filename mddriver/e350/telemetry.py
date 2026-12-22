"""Read E350 results over Modbus TCP."""

import socket
import struct
import threading
import time


class ExceptionResponse(Exception):
    pass


def receive(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("truncated response")
        data.extend(chunk)
    return data


def holding(sock, tx, unit, address, count):
    sock.sendall(struct.pack(">HHHBBHH", tx, 0, 6, unit, 3, address, count))
    sequence, protocol, length, station = struct.unpack(">HHHB", receive(sock, 7))
    if (sequence, protocol, station) != (tx, 0, unit) or length not in (3, 3 + 2 * count):
        raise OSError("unexpected Modbus response")
    pdu = receive(sock, length - 1)
    if pdu[0] == 0x83 and length == 3:
        reason = {
            1: "不支持该功能",
            2: "寄存器地址不可用",
            3: "请求参数无效",
            4: "设备故障",
            10: "网关路径不可用",
            11: "驱动器未响应，请检查设备地址和站号",
        }.get(pdu[1], "Modbus 异常")
        raise ExceptionResponse(f"{reason} (0x{pdu[1]:02X})")
    if len(pdu) != 2 + 2 * count or pdu[:2] != bytes((3, 2 * count)):
        raise OSError("unexpected register length")
    return bytes(pdu[2:])


def result_name(code):
    labels = ("正常", "浮锁", "滑牙", "未完成", "扭矩超限", "角度超限")
    return labels[code] if code < len(labels) else f"未知 ({code})"


def task(payload):
    number, torque, angle, elapsed, code = struct.unpack(">HHIHH", payload)
    return {
        "number": number,
        "torque": torque / 1000,
        "angle": angle / 10,
        "elapsed": elapsed,
        "result": result_name(code),
        "code": code,
    }


class Monitor:
    def __init__(self):
        self.lock = threading.RLock()
        self.sock = None
        self.target = None
        self.tx = 0
        self.last_read = 0
        self.timeout = 1.2
        self.cache = {}

    def clear(self):
        if self.sock:
            self.sock.close()
        self.sock = None
        self.cache.clear()

    def read(self, address, pid, unit, register, count):
        with self.lock:
            if self.target != (address, pid) or time.monotonic() - self.last_read > 15:
                self.clear()
                self.target = (address, pid)
            self.last_read = time.monotonic()
            try:
                if self.sock is None:
                    self.sock = socket.create_connection(address, timeout=1.2)
                    self.sock.settimeout(self.timeout)
                self.tx = (self.tx + 1) & 0xFFFF
                return holding(self.sock, self.tx, unit, register, count)
            except OSError:
                self.clear()
                raise

    def sample(self, address, pid, unit):
        with self.lock:
            if self.target != (address, pid):
                self.clear()
                self.target = (address, pid)
            when, cached = self.cache.get(unit, (0, None))
            if cached and time.monotonic() - when < 1.5:
                return cached
            result = {"unit": unit}
            errors = []
            try:
                for key, register, count in (
                    ("task", 0x20C8, 6),
                    ("rpm", 0x20E6, 1),
                    ("outputs", 0x20F2, 1),
                    ("fault", 0x20F4, 1),
                ):
                    try:
                        payload = self.read(address, pid, unit, register, count)
                    except ExceptionResponse as exc:
                        errors.append(f"0x{register:04X} {exc}")
                        if key == "task":
                            break
                        continue
                    if key == "task":
                        result[key] = task(payload)
                    else:
                        result[key] = int.from_bytes(payload, "big", signed=key == "rpm")
            except OSError:
                self.clear()
                errors.append("通信未完成，请检查 TCP 地址、站号和驱动器")
            result["errors"] = errors
            result["sampled"] = time.time()
            self.cache[unit] = (time.monotonic(), result)
            return result
