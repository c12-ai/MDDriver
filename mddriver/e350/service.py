"""E350 Modbus TCP client, manual operation and independent result recording."""

import os
import threading
import tomllib
from contextlib import closing, nullcontext
from ipaddress import IPv4Address
from pathlib import Path
from secrets import randbits

from . import configure, drive
from .history import Recorder, Store
from .telemetry import ExceptionResponse, Monitor


class E350Service:
    def __init__(self, path: Path | None = None):
        self.path = (path or Path("e350.local.toml")).resolve()
        self.original = self.path.read_bytes() if path else None
        settings = tomllib.loads((self.original or b"").decode())
        if settings.get("mode", "tcp") != "tcp":
            raise ValueError("E350 仅接受 Modbus TCP 地址，请配置 host、port 和 unit")
        self.operator = str(IPv4Address(settings.get("operator_ip", "127.0.0.1")))
        self.admin = None
        if "admin_key_env" in settings:
            self.admin = os.getenv(settings["admin_key_env"], "")
            if len(self.admin) < 32 or not self.admin.isascii() or not self.admin.isprintable():
                raise ValueError("E350 管理员环境变量需要至少 32 个可打印 ASCII 字符")
        self.settings_lock = threading.Lock()
        self.gate = threading.Lock()
        self.interlock = threading.Lock()
        self.monitor = Monitor()
        self.revision = randbits(48)
        self.address = None
        self.controller = None
        self.unit = settings.get("unit", 1)
        self.database = self.path.parent / settings.get("database", "e350.sqlite3")
        self.recorder = None
        self.store = None
        self.worker = None
        self.closing = False
        if path:
            self.address = configure.address(settings.get("host", "127.0.0.1"), settings.get("port"), self.unit)
            policy = configure.limits(settings, self.address, self.unit, self.operator)
            self.controller = drive.Controller(policy, self.gate, self.prepare) if policy else None
            self.store = Store(self.database, self.unit)
            self._start_recorder()

    def _start_recorder(self):
        self.recorder = Recorder(self.store, self.monitor, self.target)
        if self.unit not in self.recorder.units:
            self.recorder.configure([*self.recorder.units, self.unit])
        self.worker = threading.Thread(target=self.recorder.run, name="e350-recorder", daemon=True)
        self.worker.start()

    def close(self):
        with self.interlock:
            self.closing = True
            if self.recorder:
                self.recorder.stop.set()
            if self.controller:
                self.controller.shutdown()
                if self.controller.worker:
                    self.controller.worker.join()
            if self.worker:
                self.worker.join()
            with self.monitor.lock:
                self.monitor.clear()

    def target(self):
        if self.gate.locked() or self.closing:
            raise RuntimeError("电批操作中")
        if not self.address:
            raise RuntimeError("请先设置 E350 连接")
        return configure.device_id(self.address), self.address, self.revision

    def info(self):
        host, port = self.address or ("", 502)
        return {
            "configured": bool(self.address),
            "revision": self.revision,
            "config": {"host": host, "port": port, "unit": self.unit},
            "limits": self.controller.limits if self.controller else None,
            "recording": self.recorder.states.get(self.unit) if self.recorder else None,
        }

    def prepare(self, op):
        # Controller owns gate until the stop/readback sequence has completed.
        with self.monitor.lock:
            self.monitor.clear()
        return drive.Link(self.address, self.unit, self.monitor.timeout), self.store, self.revision

    def update(self, body, local):
        if not self.interlock.acquire(blocking=False):
            raise RuntimeError("设备操作中，请稍后重试")
        try:
            if not self.gate.acquire(blocking=False):
                raise RuntimeError("电批操作中，无法修改设置")
            try:
                return self._update(body, local)
            finally:
                self.gate.release()
        finally:
            self.interlock.release()

    def _update(self, body, local):
        if self.closing or self.revision != body.revision:
            raise RuntimeError("设置已变化，请刷新页面后重试")
        if self.controller and self.controller.state()["uncertain"]:
            raise RuntimeError("电批停止未确认，禁止切换设备")
        endpoint = configure.address(body.host, body.port, body.unit)
        changed = (endpoint, body.unit) != (self.address, self.unit)
        changes = {"host": body.host, "port": body.port, "unit": body.unit, "operator_ip": self.operator}
        policy = self.controller.limits if self.controller else None
        if body.control is not None:
            if not local:
                raise PermissionError("仅本机操作员可设置真机控制权限")
            if changed and self.controller and body.control.manual:
                raise ValueError("更换设备须先撤销原设备授权并保存，重新核对限值后再启用")
            changes.update(body.control.model_dump(exclude={"confirmed"}))
            policy = configure.limits(changes, endpoint, body.unit, self.operator)
        elif changed:
            changes["manual"] = False
            policy = None

        # Probe the unit without writing any register. On a failed read the old
        # endpoint, recording cursor and control policy must remain usable.
        with self.recorder.lock if self.recorder else nullcontext(), self.monitor.lock:
            if endpoint == self.address:
                self.monitor.clear()
            try:
                with closing(drive.Link(endpoint, body.unit, self.monitor.timeout)) as link:
                    link.read(drive.COUNT, 2)
                    link.read(0x20C8, 6)
            except (OSError, ValueError, ExceptionResponse) as exc:
                raise ValueError("无法读取该站的计数和拧紧结果，请核对地址、端口和站号") from exc
            store = self.store or Store(self.database, body.unit)
            self.original = configure.save(self.path, self.original, changes)
            self.monitor.clear()
            with self.settings_lock:
                if self.controller:
                    self.controller.shutdown()
                self.address, self.unit = endpoint, body.unit
                self.revision = randbits(48)
                self.controller = drive.Controller(policy, self.gate, self.prepare) if policy else None
                if self.recorder:
                    if changed:
                        self.recorder.configure([self.unit])
                        self.recorder.states.clear()
                else:
                    self.store = store
                    self._start_recorder()
        return self.info()
