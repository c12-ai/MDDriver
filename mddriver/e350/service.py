"""E350 Modbus TCP client, manual operation and independent result recording."""

import os
import threading
import tomllib
from contextlib import closing, nullcontext
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from secrets import randbits

from . import configure, drive
from .handshake import Handshake
from .history import ControlBusy, Recorder, Store
from .telemetry import ExceptionResponse, Monitor


class E350Service:
    def __init__(self, path: Path | None = None):
        self.path = (path or Path("e350.local.toml")).resolve()
        self.original = self.path.read_bytes() if path else None
        settings = tomllib.loads((self.original or b"").decode())
        if settings.get("mode", "tcp") != "tcp":
            raise ValueError("E350 仅接受 Modbus TCP 地址，请配置 host、port 和 unit")
        self.enabled = settings.get("enabled", bool(path))
        if type(self.enabled) is not bool:
            raise ValueError("enabled 需要布尔值")
        self.operator = str(IPv4Address(settings.get("operator_ip", "127.0.0.1")))
        network = os.getenv("MDDRIVER_E350_LAN")
        self.lan = IPv4Network(network) if network else None
        if self.lan and not self.lan.is_private:
            raise ValueError("MDDRIVER_E350_LAN 请指定局域网 IPv4 网段")
        self.admin = None
        if "admin_key_env" in settings:
            self.admin = os.getenv(settings["admin_key_env"], "")
            if len(self.admin) < 32 or not self.admin.isascii() or not self.admin.isprintable():
                raise ValueError("E350 管理员环境变量需要至少 32 个可打印 ASCII 字符")
        self.settings_lock = threading.Lock()
        self.gate = threading.Lock()
        self.interlock = threading.Lock()
        self.timing = configure.timing(settings)
        self.monitor = Monitor()
        self.monitor.configure(self.timing)
        self.revision = randbits(48)
        self.address = None
        self.controller = None
        self.unit = settings.get("unit", 1)
        self.database = self.path.parent / settings.get("database", "e350.sqlite3")
        self.recorder = None
        self.store = None
        self.worker = None
        self.closing = False
        self.handshake = Handshake(self, settings)
        self.defaults = configure.process_defaults(settings)
        self.reconfirm_targets = settings.get("robot_reconfirm") is True
        if path:
            self.address = configure.address(settings.get("host", "127.0.0.1"), settings.get("port"), self.unit)
            policy = configure.limits(settings, self.address, self.unit, self.operator)
            self.controller = drive.Controller(policy, self.gate, self.prepare) if policy else None
            self.store = Store(self.database, self.unit)
            self._start_recorder()

    def in_lan(self, host):
        return self.lan is not None and IPv4Address(host) in self.lan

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
            self.handshake.close()
            if self.controller and self.controller.worker:
                self.controller.worker.join()
            if self.worker:
                self.worker.join()
            with self.monitor.lock:
                self.monitor.clear()

    def target(self):
        if self.gate.locked() or self.closing:
            raise ControlBusy("电批操作中")
        if not self.address or not self.enabled:
            raise RuntimeError("请先建立 E350 连接")
        return configure.device_id(self.address), self.address, self.revision

    def motion_blocked(self):
        controller = self.controller
        if not controller:
            return False
        state = controller.state()
        return state["busy"] or state["uncertain"] or self.handshake.in_cycle()

    def info(self):
        host, port = self.address or ("", 502)
        return {
            "configured": bool(self.address),
            "enabled": self.enabled,
            "revision": self.revision,
            "config": {"host": host, "port": port, "unit": self.unit, **self.timing},
            "limits": self.controller.limits if self.controller else None,
            "handshake": self.handshake.state(),
            "defaults": self.defaults,
            "recording": self.recorder.states.get(self.unit) if self.recorder and self.enabled else None,
        }

    def prepare(self, op):
        # Controller owns gate until the stop/readback sequence has completed.
        with self.monitor.lock:
            self.monitor.clear()
        return (
            drive.Link(self.address, self.unit, self.monitor.timeout, self.monitor.connect_timeout),
            self.store,
            self.revision,
        )

    def _check_targets(self, targets, pickup):
        if self.controller is None:
            raise RuntimeError("请先开通真机控制并确认限值")
        limits = self.controller.limits
        if (
            not targets["angle"]
            or not targets["torque"]
            or not targets["speed"]
            or not limits["minimum"] <= targets["torque"] <= limits["maximum"]
            or targets["speed"] > limits["rpm"]
        ):
            raise ValueError("请填写目标角度，并核对扭矩和速度限值")
        if pickup:
            drive.check_pickup(pickup, limits)

    def maintain_handshake(self, runtime):
        """Rebind the idle listener without modifying settings, opening a robot session or replaying a request."""
        worker = self.handshake
        if not self.enabled or not self.controller or worker.enabled or not self.interlock.acquire(blocking=False):
            return
        try:
            if (
                self.closing or worker.enabled or worker.manual_debug or worker.stop.is_set()
                or worker.state()["phase"] not in ("off", "waiting")
            ):
                return
            if not all(worker.targets.values()) or self.reconfirm_targets:
                worker.update(phase="waiting", note="请先核对并保存当前电批的通信参数")
                return
            robot = runtime.connection
            if not robot.session_connected:
                worker.update(phase="waiting", note="等待机械臂连接，连接后自动核对握手")
                return
            if robot.controller.blocked_reason:
                worker.update(phase="waiting", note="机械臂控制已锁定，恢复控制后自动核对握手")
                return
            state = self.controller.state()
            if state["uncertain"] or state["busy"] or self.gate.locked():
                worker.update(phase="waiting", note="等待电批空闲并确认停机")
                return
            self._check_targets(worker.targets, worker.pickup)
            worker.bind(runtime, worker.pickup)
            # The worker verifies communication mode and standstill after stable low REQs.
            worker.start()
        except (ValueError, RuntimeError) as exc:
            worker.update(phase="waiting", note=str(exc))
        finally:
            self.interlock.release()

    def set_handshake(self, runtime, body):
        worker = self.handshake
        generation = worker.stop_generation
        if not self.interlock.acquire(blocking=False):
            raise RuntimeError("设备操作中，请稍后重试")
        try:
            if self.closing or self.revision != body.revision or not self.address:
                raise RuntimeError("请先保存电批连接并刷新设置")
            if body.action == "disable":
                worker.enter_manual(runtime)
                with self.settings_lock:
                    self.revision = randbits(48)
                return
            if worker.enabled or not self.gate.acquire(blocking=False):
                raise RuntimeError("请先停用握手并等待电批空闲")
            try:
                if self.controller and self.controller.state()["uncertain"]:
                    raise RuntimeError("请先确认电批已停机")
                if not self.controller or not self.enabled:
                    raise RuntimeError("请先开通真机控制并确认限值")
                if body.action == "auto":
                    if not worker.manual_debug or not body.confirmed or body.robot_revision != runtime.connection.id:
                        raise RuntimeError("请刷新页面并确认退出手动调试")
                    if self.reconfirm_targets:
                        raise RuntimeError("电批已更换，请先核对并保存通信参数")
                    if all(worker.targets.values()):
                        self._check_targets(worker.targets, worker.pickup)
                    with self.settings_lock:
                        worker.resume_auto(generation)
                        worker.update(phase="waiting", note="等待自动核对握手")
                        self.revision = randbits(48)
                    return
                if self.original is None:
                    raise RuntimeError("请先保存电批连接并刷新设置")
                targets = {"torque": body.torque, "speed": body.speed, "angle": body.angle}
                preset = body.pickup.model_dump() if body.pickup else None
                if body.pickup_enabled and not preset:
                    raise ValueError("启用机器人认帽时需要填写认帽参数")
                pickup = preset if body.pickup_enabled is not False else None
                self._check_targets(targets, preset)
                entry = body.manual_entry.model_dump() if body.manual_entry else None
                if entry:
                    drive.check_entry({**targets, "entry": entry})
                if body.action == "enable":
                    worker.verify(runtime, body)
                    if worker.stop_generation != generation:
                        raise RuntimeError("已收到停止请求，未重新启用握手")
                with self.settings_lock:
                    changes = {"robot_" + k: v for k, v in targets.items()}
                    changes["robot_timeout_ms"] = body.timeout_ms
                    changes["robot_pickup_enabled"] = bool(pickup)
                    changes["robot_cap_steps"] = body.cap_steps
                    changes["robot_reconfirm"] = False
                    if preset:
                        changes.update({"robot_pickup_" + key: value for key, value in preset.items()})
                    if "manual_entry" in body.model_fields_set:
                        changes["manual_entry_enabled"] = bool(entry)
                        if entry:
                            changes.update({"manual_entry_" + key: value for key, value in entry.items()})
                    if body.free_duration_ms is not None:
                        changes["manual_free_duration_ms"] = body.free_duration_ms
                    defaults = configure.process_defaults({**tomllib.loads(self.original.decode()), **changes})
                    self.original = configure.save(self.path, self.original, changes)
                    self.defaults = defaults
                    self.reconfirm_targets = False
                    worker.cap_steps = body.cap_steps
                    worker.targets, worker.timeout_ms, worker.pickup = targets, body.timeout_ms, pickup
                    self.revision = randbits(48)
                    if body.action == "enable":
                        worker.resume_auto(generation)
                        worker.start()
            finally:
                self.gate.release()
        finally:
            self.interlock.release()

    def update(self, body, can_authorize, *, disconnect=False):
        if not self.interlock.acquire(blocking=False):
            raise RuntimeError("设备操作中，请稍后重试")
        try:
            if not self.gate.acquire(blocking=False):
                raise RuntimeError("电批操作中，无法修改设置")
            try:
                return self._update(body, can_authorize, disconnect)
            finally:
                self.gate.release()
        finally:
            self.interlock.release()

    def _update(self, body, can_authorize, disconnect):
        if self.handshake.enabled:
            raise RuntimeError("请先进入手动调试，暂停机器人握手")
        if self.closing or self.revision != body.revision:
            raise RuntimeError("设置已变化，请刷新页面后重试")
        if self.controller and self.controller.state()["uncertain"]:
            raise RuntimeError("电批停止未确认，禁止切换设备")
        if disconnect:
            if not self.recorder or not self.enabled:
                raise RuntimeError("电批尚未连接")
            with self.recorder.lock, self.monitor.lock, self.settings_lock:
                self.original = configure.save(self.path, self.original, {"enabled": False})
                self.enabled = False
                self.revision = randbits(48)
                if self.controller:
                    self.controller.shutdown()
                self.monitor.clear()
                self.recorder.states.clear()
            return self.info()
        endpoint = configure.address(body.host, body.port, body.unit)
        changed = (endpoint, body.unit) != (self.address, self.unit)
        changes = {
            "enabled": True,
            "host": body.host,
            "port": body.port,
            "unit": body.unit,
            "operator_ip": self.operator,
        }
        if changed and any(self.handshake.targets.values()):
            changes["robot_reconfirm"] = True
        timing = configure.timing({**self.timing, **body.model_dump(exclude_none=True)})
        changes.update(timing)
        policy = self.controller.limits if self.controller else None
        if body.control is not None:
            if not can_authorize:
                raise PermissionError("当前电脑没有控制授权权限")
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
                with closing(
                    drive.Link(endpoint, body.unit, timing["response_ms"] / 1000, timing["connect_ms"] / 1000)
                ) as link:
                    link.read(drive.COUNT, 2)
                    link.read(0x20C8, 6)
            except (OSError, ValueError, ExceptionResponse) as exc:
                raise ValueError("无法读取该站的计数和拧紧结果，请核对地址、端口和站号") from exc
            store = self.store or Store(self.database, body.unit)
            self.original = configure.save(self.path, self.original, changes)
            if changes.get("robot_reconfirm"):
                self.reconfirm_targets = True
            self.monitor.clear()
            with self.settings_lock:
                if self.controller:
                    self.controller.shutdown()
                self.enabled = True
                self.timing = timing
                self.defaults = configure.process_defaults(tomllib.loads(self.original.decode()))
                self.monitor.configure(timing)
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
