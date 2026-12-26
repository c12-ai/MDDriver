"""In-memory scheduling for one shared robot and AGV."""

from __future__ import annotations

import logging
import sqlite3
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from threading import Condition, Event, Thread
from time import time_ns
from typing import TYPE_CHECKING
from uuid import uuid4

from .agv import AgvError, AgvRejected, parse_target_stations, validate_navigation_options
from .config import VISION_DEFAULT_PULSE_SECONDS
from .modbus import ModbusError
from .programs import HOME_STATION, VISION_PROGRAMS, validate_int3, validate_program
from .robot import StartRejected
from .vision import VisionExecution
from .workflow import ProgramStopped, WorkflowUnknown

if TYPE_CHECKING:
    from .web import MDDriverRuntime

LOG = logging.getLogger(__name__)
MAX_TASKS = 100
HISTORY_SIZE = 30


class QueueConflict(Exception):
    """The queue changed or cannot accept this operation."""


class WaitForDevices(Exception):
    """The task can safely remain queued because execution has not started."""


def _equipment(server: MDDriverRuntime) -> tuple:
    robot = server.connection.controller
    agv = server.agv_connection.controller
    if robot is None or agv is None:
        raise WaitForDevices("请先配置机械臂和 AGV")
    arm, vehicle = robot.config, agv.config
    return (
        arm.host,
        arm.port,
        arm.unit_id,
        arm.inputs,
        arm.outputs,
        vehicle.host,
        vehicle.status_port,
        vehicle.control_port,
        vehicle.navigation_port,
        vehicle.config_port,
        vehicle.operation_port,
    )


def _bounded(body: dict, name: str, default: float, low: float, high: float, *, integer: bool = False) -> float:
    value = body.get(name, default)
    kind = int if integer else (int, float)
    if type(value) is bool or not isinstance(value, kind) or not low <= value <= high:
        raise ValueError(f"{name} 必须是 {low:g}–{high:g} 的{'整数' if integer else '数字'}")
    return value


VISION_FIELDS = {
    "program_id",
    "int2",
    "int3",
    "max_attempts",
    "force_calibration",
    "max_reshoots",
    "decision_timeout_sec",
    "trigger_timeout_sec",
    "duration_sec",
    "pre_roll_sec",
    "max_frames",
    "pulse_seconds",
    "power_int2",
}


def _parse_bool(body: dict, name: str) -> bool:
    value = body.get(name)
    if value is None:
        return False
    if type(value) is not bool:
        raise ValueError(f"{name} 必须是布尔值")
    return value


def _parse_vision(body: dict) -> dict:
    program_id = body.get("program_id")
    if program_id not in VISION_PROGRAMS or type(program_id) is not int:
        raise ValueError("视觉任务的 program_id 必须是 11 或 12")
    program, int2 = validate_program(program_id, body.get("int2"))
    if program_id == 12 and body.get("int2") is not None:
        raise ValueError("程序 12 不接受 int2")
    _, power = validate_program(2, body.get("power_int2"))
    return {
        "program_id": program_id,
        "int2": int2,
        "int3": validate_int3(program, body.get("int3")),
        "power_int2": power,
        "force_calibration": _parse_bool(body, "force_calibration"),
        "max_attempts": _bounded(body, "max_attempts", 3, 1, 10, integer=True),
        "max_reshoots": _bounded(body, "max_reshoots", 5, 0, 10, integer=True),
        "decision_timeout_sec": _bounded(body, "decision_timeout_sec", 60, 1, 600),
        "trigger_timeout_sec": _bounded(body, "trigger_timeout_sec", 120, 5, 600),
        "duration_sec": _bounded(body, "duration_sec", 2.5, 0.2, 10),
        "pre_roll_sec": _bounded(body, "pre_roll_sec", 0.5, 0, 3),
        "max_frames": _bounded(body, "max_frames", 120, 1, 300, integer=True),
        "pulse_seconds": _bounded(body, "pulse_seconds", VISION_DEFAULT_PULSE_SECONDS, 0.05, 5),
    }


def _parse_task(body: dict) -> tuple[str, dict, str | None]:
    if body.get("confirmed") is not True:
        raise ValueError("请求必须包含 confirmed: true")
    request_id = body.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or not 1 <= len(request_id) <= 128):
        raise ValueError("request_id 必须是 1–128 字符的字符串")

    kind = body.get("kind")
    common = {"kind", "confirmed", "request_id", "callback_url"}
    if kind == "program":
        if body.keys() - common - {"program_id", "int2", "int3", "force_calibration"}:
            raise ValueError("程序任务仅接受 program_id、int2、int3 和 force_calibration")
        program_id, int2 = body.get("program_id"), body.get("int2")
        program, int2 = validate_program(program_id, int2)
        int3 = validate_int3(program, body.get("int3"))
        calibrate = _parse_bool(body, "force_calibration")
        return kind, {"program_id": program_id, "int2": int2, "int3": int3, "force_calibration": calibrate}, request_id
    if kind == "vision":
        if body.keys() - common - VISION_FIELDS:
            raise ValueError("视觉任务包含未知参数")
        return kind, _parse_vision(body), request_id
    if kind == "home":
        if body.keys() - common:
            raise ValueError("回 Home 任务的站点由服务指定")
        return kind, {"target_ids": (HOME_STATION,)}, request_id
    if kind == "navigate":
        fields = {"target_ids", "source_id", "max_speed", "angle", "method"}
        if body.keys() - common - fields:
            raise ValueError("导航任务包含未知参数")
        params = {name: body[name] for name in fields if name in body}
        params["target_ids"] = parse_target_stations(body.get("target_ids"))
        if params.get("source_id") not in (None, ""):
            params["source_id"] = parse_target_stations([params["source_id"]])[0]
        validate_navigation_options(params.get("max_speed"), params.get("angle"), params.get("method"))
        return kind, params, request_id
    raise ValueError("kind 必须是 program、home、navigate 或 vision")


@dataclass(frozen=True)
class QueuedTask:
    id: str
    kind: str
    parameters: dict
    equipment: tuple = field(repr=False)
    request_id: str | None = field(repr=False)
    callback_url: str | None = field(default=None, repr=False)
    state: str = "queued"
    message: str = "等待调度"
    event_code: str = "queued"
    event_seq: int = 0
    event_at_ms: int = field(default_factory=lambda: time_ns() // 1_000_000)

    def changed(self, code: str, message: str, **updates) -> QueuedTask:
        return replace(self, message=message, event_code=code, event_seq=self.event_seq + 1,
                       event_at_ms=time_ns() // 1_000_000, **updates)

    def delivery_info(self) -> dict:
        if not self.callback_url:
            return {}
        return {"callback_enabled": True, "delivery_url": f"/api/tasks/{self.id}/deliveries"}

    def view(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "parameters": self.parameters,
            "state": self.state,
            "message": self.message,
            "event_code": self.event_code,
            "event_seq": self.event_seq,
            "event_at_ms": self.event_at_ms,
        }


class QueueExecution(VisionExecution):
    def __init__(self, server: MDDriverRuntime, progress: Callable[[str, str], None], stop: Event):
        self.server = server
        self._progress_callback = progress
        self._stop = stop
        self.running_program = None
        self._program_task = None

    def _program_started(self, connection) -> None:
        if self._program_task is not None:
            self.running_program = (self._program_task, connection, self._robot_stop_count)

    def _task_progress(self, message: str) -> None:
        self._progress_callback(message, "progress")

    def _program_progress(self, message: str, code: str) -> None:
        self._progress_callback(message, code)

    def _check_execution_open(self) -> None:
        if self._stop.is_set():
            raise WorkflowUnknown("服务正在停止，任务执行结果待确认")

    def execute(self, task: QueuedTask) -> str:
        lock = self.server.workflow_command
        while not lock.acquire(timeout=0.2):
            self._check_execution_open()
        try:
            self._check_execution_open()
            if task.equipment != _equipment(self.server):
                raise WaitForDevices("设备地址或 I/O 映射已变化，请核对等待中的任务")
            robot, agv = self.server.connection, self.server.agv_connection
            if not robot.session_connected or not agv.session_connected:
                raise WaitForDevices("请连接机械臂和 AGV，再恢复调度")
            if robot.blocked_reason:
                raise WaitForDevices(robot.blocked_reason)
            assert robot.controller is not None
            self._robot_stop_count = robot.controller.stop_count
            self._wait_for_previous_task()
            params = task.parameters
            if task.kind == "vision":
                return self._execute_vision(task)
            if task.kind == "program":
                self._program_task = task
                program_id = params["program_id"]
                result = self._execute_program(
                    program_id,
                    params["int2"],
                    params.get("int3"),
                    force_calibration=bool(params.get("force_calibration", False)),
                )
                if result["outcome"] == "unknown":
                    raise WorkflowUnknown(result["message"])
                if result["outcome"] != "started":
                    raise StartRejected(result["message"])
                self._wait_for_program_completion(program_id)
                return f"程序 {program_id} 已确认完成"
            targets = params["target_ids"]
            result, trip = self._execute_navigation(targets, params, allow_same_station=True)
            if trip is None:
                return result["message"]
            self._wait_for_arrival(trip, program_follows=False)
            return f"AGV 已确认到达 {trip.target} 并停稳"
        finally:
            self.running_program = None
            self._program_task = None
            lock.release()


class TaskQueue:
    def __init__(self, server: MDDriverRuntime):
        self._server = server
        self._condition = Condition()
        self._stop = Event()
        self._pending: list[QueuedTask] = []
        self._active: QueuedTask | None = None
        self._history: deque[QueuedTask] = deque(maxlen=HISTORY_SIZE)
        self._paused = False
        self._pause_reason: str | None = None
        self._runner = QueueExecution(server, self._progress, self._stop)
        self._worker = Thread(target=self._work, name="mddriver-queue", daemon=True)
        self._worker.start()

    def tightening_owner(self, plan):
        owner = self._runner.running_program
        if not owner or self._stop.is_set():
            return None
        task, connection, stops = owner
        robot = connection.controller
        if (connection is self._server.connection and robot is not None
                and robot.stop_count == stops and task.parameters["program_id"] == plan):
            return task.id, task.request_id
        return None

    @property
    def has_active(self) -> bool:
        with self._condition:
            return self._active is not None

    @property
    def paused_and_idle(self) -> bool:
        with self._condition:
            return self._paused and self._active is None

    @property
    def has_tasks(self) -> bool:
        with self._condition:
            return self._active is not None or bool(self._pending)

    def view(self) -> dict:
        with self._condition:
            return {
                "request_lookup": 1,
                "receipts_persistent": self._server.request_store is not None,
                "generation": self._server.events.generation,
                "paused": self._paused,
                "pause_reason": self._pause_reason,
                "active": self._active.view() if self._active is not None else None,
                "pending": [task.view() for task in self._pending],
                "history": [task.view() for task in reversed(self._history)],
            }

    def task_view(self, task_id: str) -> dict | None:
        with self._condition:
            for task in (self._active, *self._pending, *self._history):
                if task is not None and task.id == task_id:
                    return {"task": task.view(), "paused": self._paused, "pause_reason": self._pause_reason}
            saved = self._server.request_store
            if saved and (task := saved.receipt(task_id=task_id)):
                return {"task": task, "paused": self._paused, "pause_reason": self._pause_reason}
        return None

    def request_view(self, request_id: str) -> dict | None:
        with self._condition:
            for task in (self._active, *self._pending, *self._history):
                if task is not None and task.request_id == request_id:
                    return dict(task.view(), request_id=request_id)
            saved = self._server.request_store
            return saved.receipt(request_id=request_id) if saved else None

    def submit(self, body: dict) -> QueuedTask:
        kind, parameters, request_id = _parse_task(body)
        url = body.get("callback_url")
        hooks = self._server.webhooks
        if url is not None and (not isinstance(url, str) or not hooks or url not in hooks.wake):
            raise ValueError("回调地址未启用或不在允许列表中")
        with self._condition:
            if self._stop.is_set():
                raise QueueConflict("服务正在停止")
            if request_id is not None:
                for task in (self._active, *self._pending, *self._history):
                    if task is None or task.request_id != request_id:
                        continue
                    if task.kind != kind or task.parameters != parameters or task.callback_url != url:
                        raise QueueConflict("request_id 已用于其他任务")
                    return task
                if self._server.request_store:
                    try:
                        existing = self._server.request_store.reserved(request_id)
                    except sqlite3.Error as exc:
                        raise QueueConflict("无法确认请求是否已登记") from exc
                    if existing:
                        raise QueueConflict(f"请求已登记，任务 {existing[0]} 不在内存中，请核对投递记录或原请求回执")
            if len(self._pending) + (self._active is not None) >= MAX_TASKS:
                raise QueueConflict(f"队列中的任务已达到 {MAX_TASKS} 条")
            try:
                equipment = _equipment(self._server)
            except WaitForDevices as exc:
                raise QueueConflict(str(exc)) from exc
            if kind == "vision" and (self._server.camera_hub is None or self._server.vision is None):
                raise QueueConflict("未配置相机服务，无法提交视觉任务")
            task = QueuedTask(uuid4().hex, kind, parameters, equipment, request_id, url)
            try:
                if url and hooks:
                    hooks.register(task)
                elif request_id is not None and self._server.request_store:
                    self._server.request_store.register(task)
            except sqlite3.Error as exc:
                raise QueueConflict("无法登记请求，未下发任务") from exc
            self._pending.append(task)
            if kind == "vision":
                vision = self._server.vision
                assert vision is not None
                vision.register(task.id, parameters, url)
            self._condition.notify()
        self._notify()
        return task

    def reorder(self, ids: object, expected_order: object) -> None:
        if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
            raise ValueError("task_ids 必须是等待中任务 ID 的列表")
        task_ids = [item for item in ids if isinstance(item, str)]
        if not isinstance(expected_order, list) or not all(isinstance(item, str) for item in expected_order):
            raise ValueError("expected_order 必须是刷新时的等待任务 ID 列表")
        if len(ids) != len(set(ids)):
            raise ValueError("task_ids 不能重复")
        with self._condition:
            pending = {task.id: task for task in self._pending}
            if expected_order != list(pending) or set(ids) != pending.keys():
                raise QueueConflict("等待队列已变化，请刷新后重新调整")
            self._pending = [pending[task_id] for task_id in task_ids]
        self._notify()

    def cancel(self, task_id: object) -> None:
        if not isinstance(task_id, str):
            raise ValueError("task_id 必须是字符串")
        with self._condition:
            for index, task in enumerate(self._pending):
                if task.id == task_id:
                    self._pending.pop(index)
                    self._history.append(task.changed("cancelled", "已取消等待任务", state="cancelled"))
                    self._record_result(task, "cancelled", "已取消等待任务")
                    break
            else:
                raise QueueConflict("只可取消正在等待的任务")
        self._notify()

    def pause(self) -> None:
        with self._condition:
            self._paused = True
            if self._pause_reason is None:
                self._pause_reason = "已暂停调度"
        self._notify()

    def resume(self) -> None:
        with self._condition:
            self._paused = False
            self._pause_reason = None
            self._condition.notify()
        self._notify()

    def recover(self, expected_order: list[str]) -> int:
        with self._condition:
            if self._active is not None:
                raise QueueConflict("仍有任务执行中，请等待任务结束")
            if expected_order != [task.id for task in self._pending]:
                raise QueueConflict("等待队列已变化，请刷新后重新确认")
            count = len(self._pending)
            self._paused = False
            self._pause_reason = None
            for task in self._pending:
                self._record_result(task, "cancelled", "恢复控制时取消等待任务")
            self._history.extend(
                task.changed("cancelled", "恢复控制时取消等待任务", state="cancelled") for task in self._pending
            )
            self._pending.clear()
        self._notify()
        return count

    def _notify(self) -> None:
        self._server.publish_queue()

    def _record_result(self, task: QueuedTask, state: str, message: str) -> None:
        if task.request_id is not None and not task.callback_url and self._server.request_store:
            try:
                self._server.request_store.result(task.id, state, message)
            except sqlite3.Error:
                LOG.exception("请求回执写入失败，保留请求号并暂停后续调度")
                self._paused = True
                self._pause_reason = "原任务结果未能保存，请现场核对"
        if task.kind == "vision" and self._server.vision is not None:
            self._server.vision.finish(task.id, state, message)
        if task.callback_url:
            assert self._server.webhooks is not None  # Checked on admission.
            data = {"state": state, "message": message}
            if task.kind == "vision":
                assert self._server.vision is not None
                view = self._server.vision.view(task.id)
                assert view is not None
                data.update(verdict=view["verdict"], capture_seq=view["capture_seq"])
            self._server.webhooks.emit(task.id, task.callback_url, f"task.{state}", data)

    def close(self) -> None:
        self._stop.set()
        with self._condition:
            self._condition.notify()
        self._worker.join()

    def _progress(self, message: str, code: str = "progress") -> None:
        with self._condition:
            assert self._active is not None
            self._active = self._active.changed(code, message)
        self._notify()

    def _work(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._stop.is_set() or (self._pending and not self._paused))
                if self._stop.is_set():
                    return
                task = self._pending.pop(0).changed("checking", "正在检查设备状态", state="running")
                self._active = task
                if task.callback_url:
                    assert self._server.webhooks is not None
                    self._server.webhooks.emit(task.id, task.callback_url, "task.started", {"state": "running"})
            self._notify()
            try:
                message = self._runner.execute(task)
                state = "completed"
            except WaitForDevices as exc:
                state, message = "queued", str(exc)
            except (WorkflowUnknown, TimeoutError, ModbusError, AgvError) as exc:
                state, message = "unknown", str(exc)
            except ProgramStopped as exc:
                state, message = "cancelled", str(exc)
            except (StartRejected, AgvRejected, ValueError) as exc:
                state, message = "failed", str(exc)
            except Exception:
                LOG.exception("队列任务 %s 异常中止", task.id)
                state, message = "unknown", "任务异常中止，执行结果待确认"
            with self._condition:
                result = self._active.changed(state, message, state=state)
                self._record_result(task, state, message)
                if state == "queued":
                    self._pending.insert(0, result)
                else:
                    self._history.append(result)
                self._active = None
                if state != "completed":
                    self._paused, self._pause_reason = True, message
            self._notify()
