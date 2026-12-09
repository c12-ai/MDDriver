"""Test double for the Linux-only `flexiv_amr` wheel: SEER framing over TCP to tests/seer_peer.py.

Patch it in with `patch.object(mddriver.agv, "_flexiv_amr", fake_amr_sdk)` to run the AGV paths on machines
without the real SDK.
"""

import json
import socket
import struct
import threading


class AmrException(Exception): ...


class AmrConnectionError(AmrException): ...


class AmrIOError(AmrException): ...


class AmrRobotError(AmrException): ...


class AmrTimeoutError(AmrException): ...


class _Obj:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class SeerPortOptions(_Obj):
    pass


class SeerTimeoutOptions(_Obj):
    pass


class SeerAmrOptions:
    def __init__(self):
        self.auto_connect = False
        self.auto_reconnect = False
        self.host = ""
        self.ports = SeerPortOptions()
        self.time_out = SeerTimeoutOptions()


class SeerPathNaviCommand:
    def __init__(self):
        self.source_id = None
        self.id = None
        self.task_id = None
        self.max_speed = None
        self.angle = None
        self.method = None


class SeerAmrClient:
    def __init__(self, options):
        self._o = options
        self._connected = False
        self._seq = 0
        self._lock = threading.Lock()

    def _call(self, port, msg_type, body=None):
        raw = json.dumps(body or {}).encode()
        with self._lock:
            self._seq = (self._seq + 1) % 65535
            seq = self._seq
        try:
            with socket.create_connection((self._o.host, port), timeout=3) as sock:
                sock.sendall(struct.pack(">BBHIH6s", 0x5A, 1, seq, len(raw), msg_type, b"\0" * 6) + raw)
                header = self._read(sock, 16)
                length = struct.unpack(">BBHIH", header[:10])[3]
                reply = json.loads(self._read(sock, length) or b"{}")
        except OSError as exc:
            self._connected = False
            raise AmrIOError(str(exc)) from exc
        if reply.get("ret_code", 0) != 0:
            raise AmrRobotError(reply.get("err_msg", "rejected"))
        return reply

    @staticmethod
    def _read(sock, size):
        data = b""
        while len(data) < size:
            chunk = sock.recv(size - len(data))
            if not chunk:
                raise OSError("closed")
            data += chunk
        return data

    def connect(self):
        try:
            socket.create_connection((self._o.host, self._o.ports.status_port), timeout=3).close()
        except OSError as exc:
            raise AmrConnectionError(str(exc)) from exc
        self._connected = True

    def disconnect(self):
        self._connected = False

    def is_connected(self):
        return self._connected

    def _status(self, msg_type):
        return self._call(self._o.ports.status_port, msg_type)

    def get_amr_info(self):
        r = self._status(1000)
        return _Obj(
            amr_id=r["id"],
            amr_name=r["vehicle_id"],
            amr_model_name=r["model"],
            robokit_version=r["version"],
            current_map=r["current_map"],
            amr_note=r["robot_note"],
        )

    def get_amr_pose(self):
        r = self._status(1004)
        return _Obj(
            **{
                k: r[k]
                for k in ("x", "y", "angle", "confidence", "localization_method", "current_station", "last_station")
            }
        )

    def get_amr_speed(self):
        r = self._status(1005)
        return _Obj(vx=r["vx"], vy=r["vy"], w=r["w"], is_stop=r["is_stop"])

    def get_block_status(self):
        r = self._status(1006)
        return _Obj(**{k: r[k] for k in ("blocked", "block_reason", "block_id", "slowed", "slow_reason")})

    def get_battery_status(self):
        r = self._status(1007)
        return _Obj(
            **{
                k: r[k]
                for k in (
                    "battery_level",
                    "battery_temp",
                    "voltage",
                    "current",
                    "battery_cycle",
                    "charging",
                    "manual_charge",
                    "auto_charge",
                )
            }
        )

    def get_emergency_status(self):
        r = self._status(1012)
        return _Obj(
            emergency=r["emergency"], driver_emc=r["driver_emc"], soft_emc=r["soft_emc"], electric=r["electric"]
        )

    def get_navigation_status(self):
        r = self._status(1020)
        return _Obj(**{k: r[k] for k in ("task_status", "task_type", "target_id", "finished_path", "unfinished_path")})

    def get_location_status(self):
        return self._status(1021)["reloc_status"]

    def get_task_status(self):
        r = self._status(1110)["task_status_package"]
        return _Obj(
            **{k: r[k] for k in ("percentage", "distance", "closest_target", "source_name", "target_name", "info")}
        )

    @staticmethod
    def _segment(command):
        body = {"source_id": command.source_id, "id": command.id, "task_id": command.task_id}
        for name in ("max_speed", "angle", "method"):
            if getattr(command, name) is not None:
                body[name] = getattr(command, name)
        return body

    def execute_fixed_path_navigation(self, command):
        self._call(self._o.ports.navigation_port, 3051, self._segment(command))
        return True

    def execute_specified_path_navigation(self, commands):
        self._call(self._o.ports.navigation_port, 3066, {"move_task_list": [self._segment(c) for c in commands]})
        return True

    def pause_navigation(self):
        self._call(self._o.ports.control_port, 3001)
        return True

    def resume_navigation(self):
        self._call(self._o.ports.control_port, 3002)
        return True

    def cancel_navigation(self):
        self._call(self._o.ports.control_port, 3003)
        return True

    def clear_errors(self):
        self._call(self._o.ports.control_port, 4009)
        return True
