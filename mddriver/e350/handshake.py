"""One request per low/high cycle on the existing Flexiv session."""

import threading
import time
from contextlib import closing

from . import drive, events

REQ = 32
PICKUP_REQ = 33
LINES = {"busy": 32, "done": 33, "ok": 34, "pickup_busy": 35, "pickup_done": 36, "pickup_ok": 37}
POLL = 0.08
ACK_TIMEOUT = 10.0
PICKUP_RESULT_HOLD = 1.0


class SessionChanged(RuntimeError):
    """The idle listener must bind to the current robot connection again."""


class Handshake:
    def __init__(self, service, settings):
        self.service = service
        self.manual_debug = False
        self.stop_generation = 0
        self.cap_steps = settings.get("robot_cap_steps") is True
        self.targets = {key: settings.get("robot_" + key) for key in ("torque", "angle", "speed")}
        for key, maximum in (("torque", 65535), ("angle", 3600000), ("speed", 2000)):
            value = self.targets[key]
            if value is not None and (type(value) is not int or not 1 <= value <= maximum):
                raise ValueError(f"robot_{key} 需要 1–{maximum} 的整数")
        self.timeout_ms = settings.get("robot_timeout_ms", 30000)
        self.pickup = None
        if settings.get("robot_pickup_enabled") is True:
            self.pickup = {key: settings.get("robot_pickup_" + key) for key in ("speed", "limit", "duration_ms")}
            drive.check_pickup(self.pickup, {"rpm": 2000, "maximum": 65535})
        if type(self.timeout_ms) is not int or not 1000 <= self.timeout_ms <= 120000:
            raise ValueError("robot_timeout_ms 需要 1000–120000 ms 整数")
        self.thread = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.data = {
            "phase": "off",
            "note": "握手未启用",
            "req": None,
            "pickup_req": None,
            "action": None,
            **dict.fromkeys(LINES),
        }

    @property
    def enabled(self):
        return bool(self.thread and self.thread.is_alive())

    def in_cycle(self):
        with self.lock:
            return self.data["phase"] in ("running", "done", "ack_timeout") or (
                self.data["phase"] == "sync" and bool(self.data["busy"] or self.data["pickup_busy"])
            )

    def state(self):
        with self.lock:
            return dict(
                self.data, enabled=self.enabled, manual_debug=self.manual_debug,
                stopped=self.stop.is_set() and not self.manual_debug,
                timeout_ms=self.timeout_ms, pickup=self.pickup, **self.targets,
            )

    def update(self, **values):
        with self.lock:
            changed = any(self.data.get(k) != v for k, v in values.items())
            self.data.update(values)
        if changed:
            events.emit("handshake", **values)

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()

    def request_stop(self):
        with self.lock:
            self.stop_generation += 1
            self.stop.set()

    def resume_auto(self, generation):
        with self.lock:
            if generation != self.stop_generation:
                raise RuntimeError("已收到停止请求，未重新启用握手")
            self.manual_debug = False
            self.stop.clear()

    def enter_manual(self, runtime):
        # Serialize with the ready -> running transition; release the robot lock before joining.
        if self.enabled:
            if not runtime.operation.acquire(timeout=0.3):
                raise RuntimeError("机械臂反馈忙，请稍后进入调试")
            try:
                if self.in_cycle():
                    raise RuntimeError("请等待本轮结束并清除 REQ，需要中断时请使用停止电批")
                self.stop.set()
            finally:
                runtime.operation.release()
        self.close()
        self.manual_debug = True
        self.update(phase="off", note="手动调试中，机器人握手已暂停")

    def bind(self, runtime, pickup):
        robot = runtime.connection
        if not robot.session_connected or not robot.allow_start or robot.controller.blocked_reason:
            raise RuntimeError("请先连接机械臂并确认允许写入反馈")
        config = robot.controller.config
        if 6 in config.control_addresses or REQ in vars(config.outputs).values():
            raise RuntimeError("BitIn32–34 或 BitOut32 与机械臂控制映射冲突")
        if pickup and PICKUP_REQ in vars(config.outputs).values():
            raise RuntimeError("BitOut33 与机械臂控制映射冲突")
        if not self.service.enabled or not self.service.controller:
            raise RuntimeError("请先连接电批、核对限值并授权真机控制")
        self.runtime, self.robot = runtime, robot

    def verify(self, runtime, body):
        self.bind(runtime, body.pickup)
        if not body.confirmed or body.robot_revision != self.robot.id:
            raise RuntimeError("请核对当前机械臂连接并确认启用")
        with closing(self.service.prepare("verify")[0]) as link:
            self.service.controller.idle(link, 1)

    def start(self):
        if self.stop.is_set():
            raise RuntimeError("已请求停止，请重新核对后再启用")
        self.update(
            phase="sync", note="等待 REQ 归零并核对停机", req=None, pickup_req=None, action=None, **dict.fromkeys(LINES)
        )
        self.thread = threading.Thread(target=self.run, name="e350-handshake", daemon=False)
        self.thread.start()

    def check_session(self):
        if self.stop.is_set() or self.runtime.shutdown_event.is_set():
            raise drive.Cancelled()
        if (
            self.runtime.connection is not self.robot
            or not self.robot.session_connected
            or self.robot.controller.blocked_reason
        ):
            raise SessionChanged("机械臂连接或控制状态已变化")

    def sample(self):
        self.check_session()
        try:
            status = self.robot.controller.read_status()
        except Exception:
            # A failed read can close the session before the next poll.
            self.check_session()
            raise
        self.update(req=status.bit_out(REQ), pickup_req=status.bit_out(PICKUP_REQ) if self.pickup else None)
        return status

    def request(self, status):
        if self.pickup and status.bit_out(PICKUP_REQ):
            return "conflict" if status.bit_out(REQ) else "pickup"
        return "tighten" if status.bit_out(REQ) else None

    def feedback(self, action, **values):
        prefix = "pickup_" if action == "pickup" else ""
        self.write(**{prefix + key: value for key, value in values.items()})

    def write(self, **lines):
        # Caller owns runtime.operation. Keep FC05 ordering even for a negative result.
        for name, value in lines.items():
            self.check_session()
            try:
                self.robot.controller.write_bit_input(LINES[name], value)
            except Exception as exc:
                events.emit("coil_error", bit=LINES[name], value=value, error=type(exc).__name__)
                self.update(**{name: None})
                raise
            events.emit("coil_ack", bit=LINES[name], value=value)
            self.update(**{name: value})

    def check_agv(self):
        vehicle = self.runtime.agv_connection
        if self.runtime.workflow.navigation is not None:
            raise RuntimeError("AGV 导航尚未结束")
        if vehicle.session_connected:
            if not self.runtime.agv_operation.acquire(timeout=0.3):
                raise RuntimeError("无法确认 AGV 空闲")
            try:
                status = vehicle.controller.read_status()
                if (
                    not status.speed["is_stop"]
                    or status.emergency["active"]
                    or status.navigation["task_status"] not in (0, 4, 5, 6)
                ):
                    events.emit(
                        "agv_interlock", stopped=status.speed["is_stop"], emergency=status.emergency["active"],
                        navigation=status.navigation["task_status"],
                    )
                    raise RuntimeError("AGV 状态不允许电批动作")
            finally:
                self.runtime.agv_operation.release()

    @staticmethod
    def permitted(status):
        return (
            status.running
            and status.motor
            and status.remote
            and status.safety_ok
            and not status.fault
            and not status.paused
        )

    def cycle(self, plan, action, owner):
        pickup = action == "pickup"
        deadline = time.monotonic() + self.timeout_ms / 1000
        vehicle = self.runtime.agv_connection
        vehicle_connected = vehicle.session_connected
        withdrawn = False
        interrupted = False

        def guard():
            nonlocal withdrawn, interrupted
            try:
                if vehicle is not self.runtime.agv_connection or (vehicle_connected and not vehicle.session_connected):
                    raise RuntimeError("AGV 连接状态变化")
                if not self.runtime.operation.acquire(timeout=0.3):
                    raise RuntimeError("机械臂反馈超时")
                try:
                    status = self.sample()
                finally:
                    self.runtime.operation.release()
                if not self.permitted(status) or status.plan_id != plan:
                    raise RuntimeError("机械臂运行状态已变化")
                request = self.request(status)
                if not request:
                    withdrawn = True
                    if pickup:
                        raise drive.PickupReleased()
                    raise drive.Cancelled()
                if request != action:
                    raise RuntimeError("电批请求冲突")
            except drive.PickupReleased:
                events.emit("pickup_released")
                raise
            except Exception as exc:
                interrupted = True
                events.emit("guard_interrupted", withdrawn=withdrawn, error=type(exc).__name__)
                raise drive.Cancelled() from None

        try:
            self.check_agv()
        except RuntimeError as exc:
            # No tool command has been sent. Keep BUSY until the robot releases this request.
            self.update(phase="sync", note=f"{exc}，未启动。请撤销请求，归零后重新待命")
            return
        targets = self.pickup if pickup else {**self.targets, "cap_steps": self.cap_steps}
        state = self.service.controller.robot_action(action, targets, deadline, guard, owner=owner)
        if state["uncertain"]:
            raise RuntimeError("停机未确认，保留 BUSY。请现场排查并执行停止核对")
        if interrupted and not withdrawn:
            raise RuntimeError("机械臂反馈中断或运行状态变化，已停止电批，请现场核对")
        with self.runtime.operation:
            status = self.sample()
            request = self.request(status)
            if request and request != action:
                raise RuntimeError("电批请求冲突，已停机，请清除请求并核对现场")
            if not pickup and (withdrawn or not request):
                self.update(phase="sync", note="REQ 提前撤销，已停机，等待稳定低电平")
                return
            if not self.permitted(status) or status.plan_id != plan:
                raise RuntimeError("机械臂程序状态变化，请现场核对")
            result = state.get("result")
            expired = time.monotonic() >= deadline
            success = (
                (withdrawn and not request and state.get("pickup_ok")) if pickup else (result and result["code"] == 0)
            )
            ok = bool(success and not expired)
            self.feedback(action, ok=ok, busy=False, done=True)
            note = (
                ("认帽转动已停止" if pickup else "合格")
                if ok
                else "超时"
                if expired
                else state["status"] + " · " + state["note"]
            )
            self.update(phase="done", note=("OK" if ok else "NG") + " · " + note + "，等待握手归零")
            self.clear_after = time.monotonic() + (PICKUP_RESULT_HOLD if pickup else 0)
            self.ack_by = time.monotonic() + ACK_TIMEOUT

    def synchronize(self):
        # Never clear a previous BUSY just because the process restarted.
        try:
            with self.service.gate, closing(self.service.prepare("verify")[0]) as link:
                self.service.controller.idle(link, 1)
        except (OSError, ValueError, drive.ExceptionResponse) as exc:
            # Retry only the read-only preflight. Discard any edge during the backoff.
            note = str(exc) if isinstance(exc, ValueError) else "无法读取电批反馈"
            self.update(phase="sync", note=f"{note}，等待重新核对停机和归零")
            self.stop.wait(3)
            return
        with self.runtime.operation:
            if not self.request(self.sample()):
                self.write(done=False, ok=False, busy=False)
                if self.pickup:
                    self.feedback("pickup", done=False, ok=False, busy=False)
                self.update(phase="ready", action=None, note="已就绪，等待 REQ 上升沿")

    def run(self):
        low = 0
        try:
            while not self.stop.wait(POLL):
                state = self.state()
                phase = state["phase"]
                with self.runtime.operation:
                    status = self.sample()
                    high = self.request(status)
                    low = 0 if high else low + 1
                    if phase == "ready" and high:
                        if high == "conflict":
                            self.update(phase="sync", note="拧紧与认帽请求同时有效，请同时归零")
                            continue
                        if not self.permitted(status):
                            self.update(phase="sync", note="机械臂未在正常运行，忽略本次请求，请先清 REQ")
                            continue
                        queue = self.runtime.task_queue
                        owner = queue.tightening_owner(status.plan_id) if queue and high == "tighten" else None
                        self.update(phase="running", action=high, note="已受理，正在核对参数和设备")
                        self.feedback(high, busy=True)
                    elif phase in ("done", "ack_timeout"):
                        if low >= 2 and time.monotonic() >= self.clear_after:
                            self.feedback(state["action"], done=False, ok=False)
                            self.update(phase="ready", action=None, note="已就绪，等待 REQ 上升沿")
                        elif high and phase == "done" and time.monotonic() >= self.ack_by:
                            self.update(phase="ack_timeout", note="REQ 归零超时，保留结果，不重复启动")
                        continue
                if phase == "sync" and low >= 2:
                    self.synchronize()
                    low = 0
                elif phase == "ready" and high:
                    with events.operation():
                        events.emit("robot_request", action=high, plan=status.plan_id, timeout_ms=self.timeout_ms)
                        self.cycle(status.plan_id, high, owner)
        except drive.Cancelled:
            pass
        except Exception as exc:
            # Only an idle listener may rebind. Never clear an uncertain BUSY or a pending result.
            if isinstance(exc, SessionChanged) and self.state()["phase"] in ("sync", "ready") and not self.in_cycle():
                self.update(phase="waiting", note="等待机械臂连接和控制锁恢复，恢复后自动核对归零")
                return
            events.emit("handshake_error", error=type(exc).__name__)
            note = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else "设备通信中断，请现场核对后重新启用"
            self.update(phase="fault", note=note)
            return
        self.update(phase="off", note="握手已停用")
