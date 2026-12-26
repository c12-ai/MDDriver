"""Camera handshake workflows: robot plans 11 and 12 wait for a photo and for the model's verdict.

Signals (all on the Modbus TCP session, never inside the startup control word HR 4):
  BitOut21/22/23 (robot -> service)  robot is in position; left / Head / right camera may shoot.
  BitIn20 (service -> robot)         photo taken or accepted: leave the capture pose and continue the plan.
  BitIn21 (service -> robot)         plan 11 only: press the button again.
Both replies are pulses: they are written 1, held for a moment and then always written back to 0.
"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from http import HTTPStatus
from threading import Condition, Event, Lock
from time import monotonic, sleep, time
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .cameras import CameraError
from .config import VISION_BUTTON_PRESSED_BIT, VISION_CONTINUE_BIT, VISION_RETRY_BUTTON_BIT, VISION_TRIGGER_BITS
from .execution import WorkflowExecution
from .modbus import ModbusError
from .robot import RobotStatus, StartRejected
from .workflow import WorkflowUnknown

if TYPE_CHECKING:
    from .events import EventBus
    from .task_queue import QueuedTask

LOG = logging.getLogger(__name__)
TERMINAL_STATES = frozenset({"completed", "failed", "unknown", "cancelled"})
MAX_RUNS = 100
MAX_CAPTURES = 50
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
POLL_SECONDS = 0.05
ROBOT_WATCH_SECONDS = 0.5
RELEASE_TIMEOUT_SECONDS = 60.0
PLAN_FINISH_TIMEOUT_SECONDS = 300.0

# Decisions the model may send, and what each plan accepts.
ACTIONS = ("pass", "retry_power", "retry_capture", "retry_button", "stage_error", "fail", "abort")
ALIASES = {"reshoot": "retry_capture", "handover": "stage_error"}


class VisionFailed(StartRejected):
    """The model (or the camera) ended the workflow; queued work is held for an operator."""


class VisionError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message


def allowed_actions(program_id: int, int3: int | None) -> tuple[str, ...]:
    if program_id == 11:
        return ("pass", "retry_button", "retry_capture", "fail", "abort")
    if int3 == 1:
        return ("pass", "retry_power", "retry_capture", "fail", "abort")
    return ("pass", "stage_error", "retry_capture", "fail", "abort")


def normalize_action(action: str, program_id: int) -> str:
    action = ALIASES.get(action, action)
    if action == "retry_action":
        action = "retry_button" if program_id == 11 else "retry_power"
    return action


@dataclass
class CaptureRecord:
    capture_id: str
    zip_bytes: bytes
    photo: bytes
    manifest: dict[str, Any]


class CaptureStore:
    """Bounded in-memory store of recent frame bundles."""

    def __init__(self, limit: int = MAX_CAPTURES, max_bytes: int = MAX_CAPTURE_BYTES) -> None:
        self._lock = Lock()
        self._limit = limit
        self._max_bytes = max_bytes
        self._bytes = 0
        self._items: OrderedDict[str, CaptureRecord] = OrderedDict()

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._bytes

    @staticmethod
    def _size(record: CaptureRecord) -> int:
        return len(record.zip_bytes) + len(record.photo)

    def put(self, zip_bytes: bytes, photo: bytes, manifest: dict[str, Any]) -> str:
        capture_id = uuid4().hex
        record = CaptureRecord(capture_id, zip_bytes, photo, manifest)
        with self._lock:
            self._items[capture_id] = record
            self._bytes += self._size(record)
            while len(self._items) > self._limit or (len(self._items) > 1 and self._bytes > self._max_bytes):
                _, oldest = self._items.popitem(last=False)
                self._bytes -= self._size(oldest)
        return capture_id

    def get(self, capture_id: str) -> CaptureRecord | None:
        with self._lock:
            return self._items.get(capture_id)


@dataclass
class VisionRun:
    task_id: str
    parameters: dict[str, Any]
    stage: str = "queued"
    message: str = "等待调度"
    attempt: int = 0
    capture_seq: int = 0
    captures: list[dict[str, Any]] = field(default_factory=list)
    awaiting: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)
    verdict: str | None = None
    updated_at: float = field(default_factory=time)
    callback_url: str | None = None
    deadline: float = 0
    cutoff: float = 0
    receipts: dict[int, dict] = field(default_factory=dict)
    accepted: dict[int, dict] = field(default_factory=dict)


class VisionCoordinator:
    """State shared between the queue worker (robot side) and the API (model side)."""

    def __init__(self, on_change: Callable[[dict[str, Any]], None] | None = None, webhooks=None) -> None:
        self.webhooks = webhooks
        self._cond = Condition()
        self._runs: OrderedDict[str, VisionRun] = OrderedDict()
        self.captures = CaptureStore()
        self.on_change = on_change

    def _emit(self, snapshot: dict[str, Any]) -> None:
        if self.on_change is not None:
            self.on_change(snapshot)

    # ---- robot side
    def _callback(self, run, event):
        if not run.callback_url:
            return
        data = {"stage": run.stage, "attempt": run.attempt, "capture_seq": run.capture_seq}
        deadline = None
        if run.awaiting and event:
            data.update(current_capture=run.captures[-1], allowed_actions=run.awaiting["allowed"])
            deadline = run.deadline
        assert self.webhooks is not None
        self.webhooks.emit(run.task_id, run.callback_url, event, data, deadline)

    def register(self, task_id: str, parameters: dict[str, Any], callback_url=None) -> None:
        with self._cond:
            run = self._runs[task_id] = VisionRun(task_id, dict(parameters), callback_url=callback_url)
            while len(self._runs) > MAX_RUNS:
                oldest = next((k for k, item in self._runs.items() if item.stage in TERMINAL_STATES), None)
                if oldest is None:
                    break
                del self._runs[oldest]
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)

    def _run(self, task_id: str) -> VisionRun:
        run = self._runs.get(task_id)
        if run is None:
            raise VisionError(HTTPStatus.NOT_FOUND, "视觉任务不存在或已超出保留范围")
        return run

    def set_stage(self, task_id: str, stage: str, message: str, **fields: Any) -> None:
        with self._cond:
            run = self._run(task_id)
            run.stage, run.message, run.updated_at = stage, message, time()
            for name, value in fields.items():
                setattr(run, name, value)
            if stage == "retrying":
                self._callback(run, "vision.retrying")
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)

    def finish(self, task_id: str, state: str, message: str) -> None:
        with self._cond:
            run = self._runs.get(task_id)
            if run is None:
                return
            run.stage = state
            run.message = message
            run.awaiting = None
            run.updated_at = time()
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)

    def add_capture(self, task_id: str, record: dict[str, Any]) -> dict[str, Any]:
        with self._cond:
            run = self._run(task_id)
            run.capture_seq += 1
            record = {**record, "capture_seq": run.capture_seq}
            run.captures.append(record)
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)
        return record

    def request_decision(self, task_id: str, capture: dict[str, Any], allowed: tuple[str, ...]) -> None:
        with self._cond:
            run = self._run(task_id)
            run.decision = None
            timeout = run.parameters.get("decision_timeout_sec", 60)
            run.deadline, run.cutoff = time() + timeout, monotonic() + timeout
            run.awaiting = {"capture_seq": capture["capture_seq"], "allowed": list(allowed), "photo_received": False}
            run.stage, run.message, run.updated_at = "awaiting_receipt", "已拍照，等待请求方确认收到照片", time()
            self._callback(run, "vision.capture_ready")
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)

    def set_verdict(self, task_id: str, verdict: str) -> None:
        with self._cond:
            run = self._run(task_id)
            run.verdict = verdict
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)

    def ack_receipt(self, task_id: str, capture_seq: int, received: bool, reason: str | None) -> dict[str, Any]:
        """The requester confirms (or denies) that it got the photo. Denied -> reshoot at the same pose."""
        with self._cond:
            run = self._run(task_id)
            previous = run.receipts.get(capture_seq)
            if previous and previous["received"] == received:
                return dict(previous)
            if (
                run.decision is not None
                or monotonic() >= run.cutoff
                or run.awaiting is None
                or run.stage != "awaiting_receipt"
            ):
                raise VisionError(HTTPStatus.CONFLICT, f"任务当前不在等待确认收照（阶段：{run.stage}）")
            if capture_seq != run.awaiting["capture_seq"]:
                raise VisionError(
                    HTTPStatus.CONFLICT, f"capture_seq 不匹配，当前等待第 {run.awaiting['capture_seq']} 张抓拍"
                )
            if run.captures:
                run.captures[-1]["received"] = received
                run.captures[-1]["received_at"] = time()
            if not received:
                decision = {
                    "capture_seq": capture_seq,
                    "action": "retry_capture",
                    "param": None,
                    "reason": reason or "未收到照片，请求重新拍照",
                    "decided_at": time(),
                }
                run.decision = decision
                run.decisions.append(decision)
                self._cond.notify_all()
                snapshot = self._view(run)
                result = {"capture_seq": capture_seq, "received": False, "action": "retry_capture"}
            else:
                run.awaiting["photo_received"] = True
                run.stage, run.message, run.updated_at = "awaiting_decision", "已确认收到照片，等待模型判定", time()
                self._cond.notify_all()
                snapshot = self._view(run)
                result = {"capture_seq": capture_seq, "received": True, "stage": "awaiting_decision"}
            run.receipts[capture_seq] = dict(result)
            self._callback(run, "vision.awaiting_decision" if received else None)
        self._emit(snapshot)
        return result

    def wait_decision(self, task_id: str, timeout: float, poll: Callable[[], None]) -> dict[str, Any] | None:
        """Block for the model's decision; `poll` runs every slice and may raise to abort the wait."""
        deadline = monotonic() + timeout
        while True:
            with self._cond:
                run = self._run(task_id)
                if run.decision is not None:
                    decision, run.decision, run.awaiting = run.decision, None, None
                    return decision
                remaining = min(deadline, run.cutoff) - monotonic()
                if remaining <= 0:
                    run.awaiting = None
                    return None
                self._cond.wait(timeout=min(0.25, remaining))
            poll()

    # ---- model side
    def submit_decision(
        self, task_id: str, capture_seq: int, action: str, param: int | None, reason: str | None
    ) -> dict[str, Any]:
        with self._cond:
            run = self._run(task_id)
            program_id = run.parameters["program_id"]
            previous = run.accepted.get(capture_seq)
            if previous:
                if (previous["action"], previous["param"], previous["reason"]) == (
                    normalize_action(action, program_id),
                    param,
                    reason,
                ):
                    return dict(previous)
                raise VisionError(HTTPStatus.CONFLICT, "该抓拍已接受其他判定")
            if (
                run.decision is not None
                or monotonic() >= run.cutoff
                or run.awaiting is None
                or run.stage not in ("awaiting_receipt", "awaiting_decision")
            ):
                raise VisionError(HTTPStatus.CONFLICT, f"任务当前不在等待判定（阶段：{run.stage}）")
            if capture_seq != run.awaiting["capture_seq"]:
                raise VisionError(
                    HTTPStatus.CONFLICT, f"capture_seq 不匹配，当前等待第 {run.awaiting['capture_seq']} 张抓拍"
                )
            normalized = normalize_action(action, program_id)
            if normalized not in run.awaiting["allowed"]:
                raise VisionError(
                    HTTPStatus.BAD_REQUEST, f"该程序不接受 {action}，可用：{', '.join(run.awaiting['allowed'])}"
                )
            if normalized == "retry_power" and param is not None and (type(param) is not int or param not in (0, 1)):
                raise VisionError(HTTPStatus.BAD_REQUEST, "retry_power 的 param 必须是 0（关机）或 1（开机）")
            decision = {
                "capture_seq": capture_seq,
                "action": normalized,
                "param": param,
                "reason": reason,
                "decided_at": time(),
            }
            if run.captures and run.captures[-1].get("received") is None:
                run.captures[-1]["received"] = normalized != "retry_capture"
                run.captures[-1]["received_at"] = time()
            run.decision = decision
            run.accepted[capture_seq] = dict(decision)
            self._callback(run, None)
            run.decisions.append(decision)
            self._cond.notify_all()
            snapshot = self._view(run)
        self._emit(snapshot)
        return decision

    def view(self, task_id: str) -> dict[str, Any] | None:
        with self._cond:
            run = self._runs.get(task_id)
            return self._view(run) if run is not None else None

    @staticmethod
    def _view(run: VisionRun) -> dict[str, Any]:
        params = run.parameters
        return {
            "task_id": run.task_id,
            "program_id": params["program_id"],
            "int2": params.get("int2"),
            "int3": params.get("int3"),
            "stage": run.stage,
            "message": run.message,
            "attempt": run.attempt,
            "max_attempts": params["max_attempts"],
            "capture_seq": run.capture_seq,
            "verdict": run.verdict,
            "awaiting_receipt": run.awaiting is not None and run.stage == "awaiting_receipt",
            "awaiting_decision": run.awaiting is not None and run.stage in ("awaiting_receipt", "awaiting_decision"),
            "photo_received": (
                bool(run.awaiting.get("photo_received"))
                if run.awaiting
                else (run.captures[-1].get("received") if run.captures else None)
            ),
            "allowed_actions": list(run.awaiting["allowed"]) if run.awaiting else [],
            "current_capture": dict(run.captures[-1]) if run.captures else None,
            "captures": [dict(capture) for capture in run.captures],
            "decisions": list(run.decisions),
            "finished": run.stage in TERMINAL_STATES,
        }

    def wait_for_stage(self, task_id: str, stage: str, timeout: float) -> dict[str, Any] | None:
        """Long poll: return once the task reaches `stage` (or finishes), or when `timeout` expires."""
        deadline = monotonic() + timeout
        with self._cond:
            while True:
                run = self._runs.get(task_id)
                if run is None:
                    return None
                if run.stage == stage or run.stage in TERMINAL_STATES:
                    return self._view(run)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return self._view(run)
                self._cond.wait(timeout=remaining)

    async def wait_for_stage_async(
        self, task_id: str, stage: str, timeout: float, events: EventBus, shutdown: Event
    ) -> dict[str, Any] | None:
        """Async long poll: like wait_for_stage, but parks on the event loop instead of a worker thread."""
        deadline = monotonic() + timeout
        async with events.subscribe() as queue:
            while True:
                view = self.view(task_id)  # checked after subscribing, so no update can slip through
                if view is None or view["stage"] == stage or view["finished"] or shutdown.is_set():
                    return view
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return view
                with suppress(TimeoutError):
                    await asyncio.wait_for(queue.get(), timeout=min(remaining, 1.0))


class VisionExecution(WorkflowExecution):
    """Queue-side workflow for `kind = "vision"` tasks (the queue's executor extends this)."""

    def _execute_vision(self, task: QueuedTask) -> str:
        server = self.server
        if server.camera_hub is None or server.vision is None:
            raise StartRejected("未配置相机服务，无法执行视觉任务")
        try:
            self._vision_reset_outputs(strict=True)
            if task.parameters["program_id"] == 12:
                return self._vision_plan12(task)
            return self._vision_plan11(task)
        finally:
            self._vision_reset_outputs(strict=False)

    # ---- plans
    def _vision_plan12(self, task: QueuedTask) -> str:
        params = task.parameters
        hub = self.server.camera_hub
        assert hub is not None
        int3, max_attempts = params["int3"], params["max_attempts"]
        label = "开关机拍照" if int3 == 1 else "stage 放入检测拍照"
        vision = self.server.vision
        assert vision is not None
        attempt = 0
        watching = False
        try:
            while True:
                attempt += 1
                self._vision_stage(task, "starting", f"启动程序 12（{label}，第 {attempt}/{max_attempts} 次）", attempt)
                self._vision_start(
                    12, None, int3, force_calibration=attempt == 1 and bool(params.get("force_calibration", False))
                )
                if not watching:
                    hub.begin_watch(params["pre_roll_sec"])
                    watching = True
                decision = self._vision_shoot_and_decide(task, attempt, "程序 12", allowed_actions(12, int3))
                action = decision["action"]
                if action in ("fail", "abort"):
                    reason = decision.get("reason") or action
                    raise VisionFailed(f"模型中止{label}：{reason}。机器人保持在拍照位，请现场处理")
                # Every other verdict ends plan 12 normally: BitIn20 lets the robot leave the pose.
                self._vision_pulse(VISION_CONTINUE_BIT, params["pulse_seconds"])
                self._wait_for_program_completion(12)
                if action == "pass":
                    vision.set_verdict(task.id, "pass")
                    return f"程序 12（{label}）拍照已确认通过"
                if action == "stage_error":
                    vision.set_verdict(task.id, "stage_error")
                    reason = decision.get("reason") or "stage 放置异常"
                    return f"模型判定 stage 放置异常（{reason}），程序 12 已正常结束，交由模型排布后续任务"
                if attempt >= max_attempts:  # retry_power
                    raise VisionFailed(f"{label}已重试 {max_attempts} 次仍未通过")
                self._vision_power_cycle(task, decision.get("param"))
        finally:
            if watching:
                hub.end_watch()

    def _vision_plan11(self, task: QueuedTask) -> str:
        params = task.parameters
        hub = self.server.camera_hub
        assert hub is not None
        max_attempts = params["max_attempts"]
        vision = self.server.vision
        assert vision is not None
        self._vision_stage(task, "starting", "启动程序 11（按盘上按钮）", 0)
        self._vision_start(11, params["int2"], None, force_calibration=bool(params.get("force_calibration", False)))
        hub.begin_watch(params["pre_roll_sec"])
        try:
            attempt = 0
            ignore_initial_bit30 = False
            while True:
                attempt += 1
                decision = self._vision_shoot_and_decide(
                    task, attempt, "程序 11", allowed_actions(11, None), ignore_initial_bit30=ignore_initial_bit30
                )
                action = decision["action"]
                if action == "pass":
                    self._vision_pulse(VISION_CONTINUE_BIT, params["pulse_seconds"])
                    self._wait_for_program_completion(11)
                    vision.set_verdict(task.id, "pass")
                    return "程序 11 按钮检测已确认通过"
                if action in ("fail", "abort"):
                    reason = decision.get("reason") or action
                    raise VisionFailed(f"模型判定按钮检测失败：{reason}。机器人保持在拍照位，请现场处理")
                if attempt >= max_attempts:
                    raise VisionFailed(f"按钮已重按 {max_attempts} 次仍未通过。机器人保持在拍照位，请现场处理")
                self._vision_stage(task, "retrying", "通知机器人重新按按钮", attempt)
                self._vision_pulse(VISION_RETRY_BUTTON_BIT, params["pulse_seconds"])
                ignore_initial_bit30 = self._vision_wait_released(task)
        finally:
            hub.end_watch()

    # ---- steps
    def _vision_stage(self, task: QueuedTask, stage: str, message: str, attempt: int | None = None) -> None:
        vision = self.server.vision
        assert vision is not None
        fields = {} if attempt is None else {"attempt": attempt}
        vision.set_stage(task.id, stage, message, **fields)
        self._task_progress(message)

    def _vision_start(
        self, program_id: int, int2: int | None, int3: int | None, *, force_calibration: bool = False
    ) -> None:
        result = self._execute_program(program_id, int2, int3, force_calibration=force_calibration)
        if result["outcome"] == "unknown":
            raise WorkflowUnknown(result["message"])
        if result["outcome"] != "started":
            raise StartRejected(result["message"])

    def _vision_power_cycle(self, task: QueuedTask, power_override: int | None = None) -> None:
        workflow = self.server.workflow
        assert workflow is not None
        workflow.force_calibration()  # the retried power program repeats the force-control calibration
        self._vision_stage(task, "retrying", "开关机未成功，重新执行程序 2")
        power = task.parameters["power_int2"] if power_override is None else power_override
        self._vision_start(2, power, None)
        self._wait_for_program_completion(2)

    def _vision_robot(self) -> RobotStatus:
        robot = self._workflow_robot_status()
        if not robot.safety_ok or not robot.remote or robot.fault:
            raise WorkflowUnknown("视觉握手期间出现急停、故障或远程模式变化")
        return robot

    def _vision_shoot(
        self, task: QueuedTask, attempt: int, label: str, *, ignore_initial_bit30: bool = False
    ) -> tuple[dict[str, Any], int, str, int | None]:
        """Wait for the in-position bit, remember when BitOut30 (button pressed) rose, and take the first photo."""
        params = task.parameters
        self._vision_stage(task, "waiting_capture_trigger", f"{label} 运行中，等待机器人到位信号", attempt)
        deadline = monotonic() + params["trigger_timeout_sec"]
        pressed_ms: int | None = None
        armed = not ignore_initial_bit30  # a BitOut30 left high by the previous press must fall first
        while True:
            self._check_execution_open()
            robot = self._vision_robot()
            pressed = robot.bit_out(VISION_BUTTON_PRESSED_BIT)
            if not armed:
                armed = not pressed
            elif pressed and pressed_ms is None:
                pressed_ms = int(time() * 1000)
            active = [bit for bit in VISION_TRIGGER_BITS if robot.bit_out(bit)]
            if active:
                break
            if not (robot.running or robot.paused):
                raise VisionFailed(f"{label} 已结束，但没有收到拍照到位信号")
            if monotonic() >= deadline:
                raise VisionFailed(
                    f"等待拍照到位信号超时（{params['trigger_timeout_sec']:.0f} 秒）。机器人可能停在拍照位"
                )
            sleep(POLL_SECONDS)

        bit = active[0]
        camera = VISION_TRIGGER_BITS[bit]
        capture = self._vision_capture_bundle(task, attempt, bit, camera, pressed_ms)
        return capture, bit, camera, pressed_ms

    def _vision_capture_bundle(
        self, task: QueuedTask, attempt: int, bit: int, camera: str, pressed_ms: int | None
    ) -> dict[str, Any]:
        params = task.parameters
        hub, vision = self.server.camera_hub, self.server.vision
        assert hub is not None and vision is not None
        self._vision_stage(task, "capturing", f"机器人已到位，正在用 {camera} 相机采集", attempt)
        try:
            zip_bytes, photo, manifest = hub.capture_burst_zip(
                camera,
                "rgb",
                duration_sec=params["duration_sec"],
                pre_roll_sec=params["pre_roll_sec"],
                max_frames=params["max_frames"],
                metadata={
                    "task_id": task.id,
                    "program_id": params["program_id"],
                    "attempt": attempt,
                    "bit": bit,
                    "button_pressed_ts_ms": pressed_ms,
                },
            )
        except CameraError as exc:
            raise VisionFailed(f"{camera} 相机采集失败：{exc.message}。机器人可能停在拍照位") from exc
        capture_id = vision.captures.put(zip_bytes, photo, manifest)
        return vision.add_capture(
            task.id,
            {
                "capture_id": capture_id,
                "attempt": attempt,
                "camera": camera,
                "trigger_bit": bit,
                "frame_count": manifest["frame_count"],
                "button_pressed_ts_ms": manifest.get("button_pressed_ts_ms"),
                "trigger_ts_ms": manifest["trigger_ts_ms"],
                "capture_ts_ms": manifest.get("capture_ts_ms", manifest["start_ts_ms"]),
                "press_to_trigger_ms": manifest.get("press_to_trigger_ms"),
                "press_to_capture_ms": manifest.get("press_to_capture_ms"),
                "start_ts_ms": manifest["start_ts_ms"],
                "end_ts_ms": manifest["end_ts_ms"],
                "received": None,
                "zip_url": f"/api/v1/captures/{capture_id}",
                "manifest_url": f"/api/v1/captures/{capture_id}/manifest",
                "photo_url": f"/api/v1/captures/{capture_id}/photo",
            },
        )

    def _vision_shoot_and_decide(
        self,
        task: QueuedTask,
        attempt: int,
        label: str,
        allowed: tuple[str, ...],
        *,
        ignore_initial_bit30: bool = False,
    ) -> dict[str, Any]:
        """Shoot, then hold the robot until the photo is received and the model decides. A lost photo is
        shot again at the same pose (the original button-press time is kept)."""
        capture, bit, camera, pressed_ms = self._vision_shoot(
            task, attempt, label, ignore_initial_bit30=ignore_initial_bit30
        )
        reshoots = 0
        max_reshoots = task.parameters["max_reshoots"]
        while True:
            decision = self._vision_decide(task, capture, allowed, hold=True)
            if decision["action"] != "retry_capture":
                return decision
            reshoots += 1
            if reshoots > max_reshoots:
                raise VisionFailed(f"同一拍照位重拍已达 {max_reshoots} 次仍未确认收到。机器人保持在拍照位，请现场处理")
            robot = self._vision_robot()
            if not (robot.running or robot.paused) or not robot.bit_out(bit):
                raise VisionFailed("机器人已离开拍照位，无法原地重拍")
            capture = self._vision_capture_bundle(task, attempt, bit, camera, pressed_ms)

    def _vision_decide(
        self, task: QueuedTask, capture: dict[str, Any], allowed: tuple[str, ...], *, hold: bool
    ) -> dict[str, Any]:
        params = task.parameters
        vision = self.server.vision
        assert vision is not None
        self._task_progress(f"已采集第 {capture['capture_seq']} 张（{capture['camera']}），等待模型判定")
        vision.request_decision(task.id, capture, allowed)
        last_check = 0.0

        def poll() -> None:
            nonlocal last_check
            self._check_execution_open()
            if monotonic() - last_check >= ROBOT_WATCH_SECONDS:
                last_check = monotonic()
                self._vision_robot()

        decision = vision.wait_decision(task.id, params["decision_timeout_sec"], poll)
        if decision is None:
            suffix = "机器人保持在拍照位，请现场处理" if hold else "机器人已按流程继续"
            raise VisionFailed(f"等待模型判定超时（{params['decision_timeout_sec']:.0f} 秒）。{suffix}")
        self._task_progress(f"模型判定：{decision['action']}")
        return decision

    def _vision_wait_released(self, task: QueuedTask) -> bool:
        """Wait until the robot drops the in-position bits. Returns whether BitOut30 is still high."""
        deadline = monotonic() + RELEASE_TIMEOUT_SECONDS
        while True:
            self._check_execution_open()
            robot = self._vision_robot()
            if not any(robot.bit_out(bit) for bit in VISION_TRIGGER_BITS):
                return robot.bit_out(VISION_BUTTON_PRESSED_BIT)
            if not (robot.running or robot.paused):
                raise VisionFailed("机器人程序已结束，但拍照到位信号未撤销")
            if monotonic() >= deadline:
                raise VisionFailed("等待机器人撤销拍照到位信号超时，可能没有重新按按钮")
            sleep(POLL_SECONDS)

    # ---- BitIn20/21 pulses
    def _vision_write(self, bit: int, value: bool, *, force: bool = False) -> None:
        connection = self.server.connection
        with self.server.operation:
            if force:
                controller = connection.controller
                if controller is None or not connection.session_connected:
                    raise StartRejected("机械臂 Modbus 会话未连接")
            else:
                controller = self._require_start_connection(connection)
            controller.write_bit_input(bit, value)

    def _vision_pulse(self, bit: int, seconds: float) -> None:
        """Write 1, hold, and always write 0 again, even if something fails in between."""
        try:
            self._vision_write(bit, True)
            sleep(seconds)
        finally:
            self._vision_write(bit, False, force=True)

    def _vision_reset_outputs(self, *, strict: bool) -> None:
        for bit in (VISION_CONTINUE_BIT, VISION_RETRY_BUTTON_BIT):
            try:
                self._vision_write(bit, False, force=True)
            except (ModbusError, StartRejected) as exc:
                if strict:
                    raise
                LOG.warning("无法将 BitIn%d 复位为 0：%s", bit, exc)
