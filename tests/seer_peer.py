"""Loopback SEER AMR TCP peer fixture for testing Flexiv AMR SDK integration."""

from __future__ import annotations

import json
import socket
import struct
import threading
from contextlib import suppress
from typing import TypedDict


class SeerPorts(TypedDict):
    status_port: int
    control_port: int
    navigation_port: int
    config_port: int
    operation_port: int


class _SeerModel:
    def __init__(self) -> None:
        self.amr_id = "AMR-TEST-01"
        self.amr_name = "TestAGV-01"
        self.amr_note = "test vehicle"
        self.amr_model_name = "AMB-300"
        self.robokit_version = "3.4.5"
        self.current_map = "lab_map_v1"

        self.x = 2.35
        self.y = -1.125
        self.angle = 1.5708
        self.confidence = 0.96
        self.localization_method = 1
        self.current_station = "LM1"
        self.last_station = "LM0"

        self.battery_level = 0.84
        self.battery_temp = 30.5
        self.voltage = 51.4
        self.current = -2.35
        self.battery_cycle = 42
        self.charging = False
        self.manual_charge = False
        self.auto_charge = False

        self.emergency = False
        self.driver_emc = False
        self.soft_emc = False
        self.electric = True

        self.blocked = False
        self.block_reason = -1
        self.block_id = -1
        self.slowed = False
        self.slow_reason = -1

        self.task_status = 0
        self.task_type = 0
        self.target_id = ""
        self.finished_path: list[str] = []
        self.unfinished_path: list[str] = []

        self.percentage = 0.0
        self.distance = 0.0
        self.closest_target = "LM1"
        self.source_name = ""
        self.target_name = ""
        self.info = ""

        self.vx = 0.0
        self.vy = 0.0
        self.w = 0.0
        self.is_stop = True
        self.reloc_status = 1

        self.reject_navigation = False
        self.reject_control = False
        self.status_reads: list[int] = []
        self.commands: list[tuple[int, dict]] = []
        self._lock = threading.Lock()

    def handle(self, msg_type: int, body_bytes: bytes) -> dict:
        body = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
        with self._lock:
            if msg_type == 1000:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "id": self.amr_id,
                    "vehicle_id": self.amr_name,
                    "robot_note": self.amr_note,
                    "model": self.amr_model_name,
                    "version": self.robokit_version,
                    "current_map": self.current_map,
                }
            if msg_type == 1004:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "x": self.x,
                    "y": self.y,
                    "angle": self.angle,
                    "confidence": self.confidence,
                    "localization_method": self.localization_method,
                    "current_station": self.current_station,
                    "last_station": self.last_station,
                }
            if msg_type == 1005:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "vx": self.vx,
                    "vy": self.vy,
                    "w": self.w,
                    "is_stop": self.is_stop,
                }
            if msg_type == 1006:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "blocked": self.blocked,
                    "block_reason": self.block_reason,
                    "block_id": self.block_id,
                    "slowed": self.slowed,
                    "slow_reason": self.slow_reason,
                }
            if msg_type == 1007:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "battery_level": self.battery_level,
                    "battery_temp": self.battery_temp,
                    "voltage": self.voltage,
                    "current": self.current,
                    "battery_cycle": self.battery_cycle,
                    "charging": self.charging,
                    "manual_charge": self.manual_charge,
                    "auto_charge": self.auto_charge,
                }
            if msg_type == 1012:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "emergency": self.emergency,
                    "driver_emc": self.driver_emc,
                    "soft_emc": self.soft_emc,
                    "electric": self.electric,
                }
            if msg_type == 1020:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "task_status": self.task_status,
                    "task_type": self.task_type,
                    "target_id": self.target_id,
                    "finished_path": list(self.finished_path),
                    "unfinished_path": list(self.unfinished_path),
                }
            if msg_type == 1021:
                self.status_reads.append(msg_type)
                return {"ret_code": 0, "reloc_status": self.reloc_status}
            if msg_type == 1110:
                self.status_reads.append(msg_type)
                return {
                    "ret_code": 0,
                    "task_status_package": {
                        "percentage": self.percentage,
                        "distance": self.distance,
                        "closest_target": self.closest_target,
                        "source_name": self.source_name,
                        "target_name": self.target_name,
                        "info": self.info,
                        "task_status_list": [],
                    },
                }

            self.commands.append((msg_type, body))
            if msg_type == 3051:
                if self.reject_navigation:
                    return {"ret_code": 40001, "err_msg": "station not found"}
                self.task_status = 2
                self.task_type = 3
                self.source_name = body.get("source_id", "")
                self.target_id = body.get("id", "")
                self.target_name = self.target_id
                self.finished_path = []
                self.unfinished_path = [self.target_id]
                self.is_stop = False
                self.vx = 0.5
                return {"ret_code": 0}
            if msg_type == 3066:
                if self.reject_navigation:
                    return {"ret_code": 40002, "err_msg": "path invalid"}
                segments = body.get("move_task_list", [])
                self.task_status = 2
                self.task_type = 3
                self.source_name = segments[0].get("source_id", "") if segments else ""
                self.target_id = segments[-1].get("id", "") if segments else ""
                self.target_name = self.target_id
                self.finished_path = []
                self.unfinished_path = [seg.get("id", "") for seg in segments]
                self.is_stop = False
                self.vx = 0.5
                return {"ret_code": 0}
            if msg_type == 3001:
                if self.reject_control:
                    return {"ret_code": 40003, "err_msg": "cannot pause"}
                self.task_status = 3
                self.is_stop = True
                self.vx = 0.0
                return {"ret_code": 0}
            if msg_type == 3002:
                if self.reject_control:
                    return {"ret_code": 40004, "err_msg": "cannot resume"}
                self.task_status = 2
                self.is_stop = False
                self.vx = 0.5
                return {"ret_code": 0}
            if msg_type == 3003:
                if self.reject_control:
                    return {"ret_code": 40005, "err_msg": "cannot cancel"}
                self.task_status = 6
                self.unfinished_path = []
                self.is_stop = True
                self.vx = 0.0
                return {"ret_code": 0}
            if msg_type == 4009:
                if self.reject_control:
                    return {"ret_code": 40006, "err_msg": "cannot clear"}
                return {"ret_code": 0}
            return {"ret_code": 0}


class _ChannelServer:
    def __init__(self, model: _SeerModel) -> None:
        self._model = model
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._clients: list[socket.socket] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with self._lock:
                self._clients.append(conn)
            threading.Thread(target=self._serve_client, args=(conn,), daemon=True).start()

    def _recv_exact(self, conn: socket.socket, size: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < size:
            if self._stop.is_set():
                return None
            try:
                chunk = conn.recv(size - len(buf))
            except TimeoutError:
                continue
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _serve_client(self, conn: socket.socket) -> None:
        conn.settimeout(0.2)
        try:
            while not self._stop.is_set():
                header = self._recv_exact(conn, 16)
                if header is None:
                    return
                sync, version, seq, length, msg_type = struct.unpack(">BBHIH", header[:10])
                if sync != 0x5A or version != 1:
                    return
                body = self._recv_exact(conn, length) if length else b""
                if body is None:
                    return
                reply = self._model.handle(msg_type, body)
                raw = json.dumps(reply).encode("utf-8")
                out_header = struct.pack(
                    ">BBHIH6s", 0x5A, 1, seq, len(raw), msg_type + 10000, b"\x00" * 6
                )
                conn.sendall(out_header + raw)
        except OSError:
            return
        finally:
            with suppress(OSError):
                conn.close()

    def close(self) -> None:
        self._stop.set()
        with suppress(OSError):
            self._sock.close()
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for conn in clients:
            with suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                conn.close()
        self._thread.join(timeout=2)


class SeerSimulator:
    """Five-channel loopback SEER AMR simulator matching Flexiv AMR SDK."""

    def __init__(self) -> None:
        self.model = _SeerModel()
        self._channels: dict[str, _ChannelServer] = {}

    def __enter__(self) -> SeerSimulator:
        for name in ("status", "control", "navigation", "config", "operation"):
            self._channels[name] = _ChannelServer(self.model)
        return self

    def __exit__(self, *exc_info: object) -> None:
        for channel in self._channels.values():
            channel.close()
        self._channels.clear()

    @property
    def ports(self) -> SeerPorts:
        return {
            "status_port": self._channels["status"].port,
            "control_port": self._channels["control"].port,
            "navigation_port": self._channels["navigation"].port,
            "config_port": self._channels["config"].port,
            "operation_port": self._channels["operation"].port,
        }
