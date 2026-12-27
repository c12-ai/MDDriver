"""Read-only feedback for the three workpiece programs. Never drives robot commands."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import NamedTuple

from .config import OUTPUT_INT_BASE
from .modbus import ModbusClient
from .programs import ASSEMBLY_TORQUE_MNM


@dataclass(frozen=True)
class JobSpec:
    part: str
    count: int
    first_output: int
    assembly: bool

    @property
    def address(self) -> int:
        return OUTPUT_INT_BASE + 2 * self.first_output

    @property
    def words(self) -> int:
        return 6 if self.assembly else 4

    def decode(self, raw: tuple[int, ...]) -> Reading | None:
        if len(raw) * 2 != self.words:
            return None
        if raw[0] in (10, 100, 102):
            return Reading(raw, None, None, None)
        part = raw[0] if self.assembly else None
        if part is not None:
            if part not in range(4):
                return None
            if part < 3:
                # Before installation, neither zero nor a retained value denotes an active screw.
                return Reading(raw, part, None, None)
        screw, action = raw[-2:]
        if 10 in (screw, action):
            return Reading(raw, part, None, None)
        if not self.assembly:
            action -= 1
        if screw not in range(self.count) or action not in range(4):
            return None
        return Reading(raw, part, screw, action)

    def labels(self, reading: Reading) -> list[str]:
        if reading.raw[0] in (10, 100, 102):
            return [str(reading.raw[0]), *(["待作业"] * (len(reading.raw) - 1))]
        labels = []
        if reading.part is not None:
            labels.append(PART_STEPS[reading.part] + self.part)
        labels.append("钉号 · 待装配" if reading.screw is None else f"钉号 {reading.screw}")
        labels.append("动作 · 待装配" if reading.action is None else SCREW_STEPS[reading.action])
        return labels


PROGRAMS = {
    15: JobSpec("电机", 2, 7, assembly=True),
    17: JobSpec("背板", 6, 10, assembly=False),
    16: JobSpec("导轨", 3, 12, assembly=True),
}
FIRST_OUTPUT = min(spec.first_output for spec in PROGRAMS.values())
PROGRESS_START = OUTPUT_INT_BASE + 2 * FIRST_OUTPUT
PROGRESS_END = max(spec.address + spec.words for spec in PROGRAMS.values())
PART_STEPS = ("开始取", "已取到", "开始安装", "已装好")
SCREW_STEPS = ("开始取钉", "取钉完成", "正在拧紧", "拧紧动作结束")


class Reading(NamedTuple):
    raw: tuple[int, ...]
    part: int | None
    screw: int | None  # zero-based, None until the part is installed
    action: int | None  # normalized 0–3

    @property
    def point(self) -> int | None:
        return None if self.screw is None else self.screw + 1


def decode_outputs(words: tuple[int, ...]) -> tuple[int, ...]:
    def dint(low: int, high: int) -> int:
        return low + ((high if high < 0x8000 else high - 0x10000) << 16)

    return tuple(dint(*words[i : i + 2]) for i in range(0, len(words), 2))


def read_snapshot(client: ModbusClient, program: int) -> Reading | None:
    """Read one contiguous group twice. The sketch has no sequence or round register."""
    spec = PROGRAMS[program]
    words = client.read_holding(spec.address, spec.words)
    if len(words) != spec.words or words != client.read_holding(spec.address, spec.words):
        return None

    return spec.decode(decode_outputs(words))


class JobProgress:
    """One confirmed program start. All writers hold runtime.operation."""

    def __init__(
        self,
        program: int,
        task_id: str | None,
        baseline: Reading | None,
        notify: Callable[[], None],
        *,
        calibration_required: bool | None = None,
        driver_state: Callable[[], dict] | None = None,
    ):
        self.program = program
        self.spec = PROGRAMS[program]
        self.task_id = task_id
        self.baseline = baseline
        self.notify = notify
        self.started = monotonic()
        self.calibration = "unknown"
        self.calibration_required = calibration_required
        self.driver_state = driver_state
        self.current: Reading | None = None
        self.attempts: list[dict] = []
        self.passed: set[int] = set()
        self.finished: set[int] = set()
        self.pending: dict | None = None
        self.unbound = False
        self.closed = False
        self.view: dict = {}
        self._update("waiting", "等待机器人发布本轮进度")

    def _update(self, phase: str, note: str = "") -> None:
        current = self.current
        spec = self.spec
        action = ""
        if current is not None:
            if current.raw[0] in (10, 100, 102):
                action = {
                    "initializing": "初始化，等待作业",
                    "calibrating": "力控标定中",
                    "completed": "力控标定完成",
                    "skipped": "本轮未做力控标定",
                    "unknown": "标定阶段结束，未确认是否标定",
                }[self.calibration]
            elif current.action is not None:
                action = SCREW_STEPS[current.action]
            elif current.part is not None:
                action = PART_STEPS[current.part] + spec.part
            else:
                action = "等待螺钉动作"
        view = {
            "calibration": self.calibration,
            "calibration_required": self.calibration_required,
            "driver": {**self.driver_state(), "latest": self.attempts[-1] if self.attempts else None}
            if self.driver_state is not None
            else None,
            "task_id": self.task_id,
            "program_id": self.program,
            "target_torque": ASSEMBLY_TORQUE_MNM[self.program] / 1000,
            "phase": phase,
            "note": note,
            "elapsed": int(monotonic() - self.started),
            "io": list(current.raw) if current else None,
            "labels": spec.labels(current) if current else [],
            "first_output": spec.first_output,
            "address": spec.address,
            "screw": current.screw if current else None,
            "part": spec.part,
            "part_state": current.part if current else None,
            "point": current.point if current else None,
            "total": spec.count,
            "action": action,
            "action_index": current.action if current else None,
            "attempts": self.attempts.copy(),
            "finished": sorted(self.finished),
            "passed": sorted(self.passed),
        }
        if view != self.view:
            initial = not self.view
            self.view = view
            if not initial:
                self.notify()

    def refresh_driver(self) -> None:
        if not self.closed:
            self._update(self.view["phase"], self.view["note"])

    def end_unconfirmed(self, note: str) -> None:
        if not self.closed:
            self.closed = True
            self._update("unknown", note)

    def observe(
        self, reading: Reading | None, *, paused: bool = False, stopped: bool = False, passive: bool = False
    ) -> bool:
        """Return whether this sample can bind a new automatic tightening request."""
        if self.closed:
            return False
        prev = self.current
        if reading is None:
            if stopped:
                self.end_unconfirmed("程序已停止，未取得稳定的收尾信号")
            else:
                self._update("stale", "两次读取不一致或编码无效，保留上次确认值")
            return False
        if prev is None and not passive:
            initial = (
                reading.raw[0] in (10, 100) or reading.part == 0 or (not self.spec.assembly and reading.raw == (0, 1))
            )
            if not initial and (self.baseline is None or reading == self.baseline):
                if stopped:
                    self.end_unconfirmed("未观察到本轮反馈变化")
                else:
                    self._update("waiting", "等待本轮起始信号，忽略上轮残留值")
                return False
        point, action = reading.point, reading.action
        if reading != prev:
            if prev and prev.part == 3 and reading.part != 3:
                self.end_unconfirmed("装配状态已重置，需核对工件和程序轮次")
                return False
            code = reading.raw[0]
            if code == 10:
                self.calibration = "initializing"
            elif code == 100:
                self.calibration = "calibrating"
            elif code == 102 and (not prev or prev.raw[0] != 102):
                prior = prev or self.baseline
                self.calibration = (
                    "completed"
                    if prev and prev.raw[0] == 100
                    else "skipped"
                    if prior and prior.raw[0] == 10
                    else "unknown"
                )
            self.current = reading
            if point is not None and action != 3:
                self.passed.discard(point)
                self.finished.discard(point)
            if action == 3 and point is not None:
                self.finished.add(point)
                if self.pending and self.pending["point"] == point and self.pending["ok"]:
                    self.passed.add(point)
                else:
                    self.passed.discard(point)
            self.pending = None
        if stopped:
            if (
                action == 3
                and len(self.passed) == self.spec.count
                and not self.unbound
                and (not self.calibration_required or self.calibration == "completed")
            ):
                self.closed = True
                self._update("completed", "程序已停止，全部螺钉均已核对合格")
            else:
                if self.calibration_required and self.calibration != "completed":
                    self.end_unconfirmed("程序已停止，未确认本轮要求的力控标定")
                else:
                    self.end_unconfirmed("程序已停止，动作或电批结果未全部确认")
            return False
        if paused:
            self._update("paused", "机器人已暂停，保留当前步骤")
        elif self.calibration_required and self.calibration == "skipped":
            self._update("attention", "已要求力控标定，但机器人直接返回 102")
        elif action == 3 and point not in self.passed:
            last = self.attempts[-1] if self.attempts else None
            if last and last["point"] == point and not last["ok"]:
                self._update("attention", last["result"])
            else:
                self._update("stale", "机器人已拧完，缺少对应的电批合格结果")
        elif self.unbound:
            self._update("stale", "有拧紧请求无法关联钉号，需核对本轮结果")
        elif len(self.passed) == self.spec.count:
            self._update("finishing", "全部螺钉已合格，等待程序停止")
        elif self.pending:
            self._update("running", "已收到电批结果，等待机器人反馈拧完")
        else:
            self._update("running")
        return not passive and not paused and action == 2

    def record(self, binding: Reading | None, result: dict | None, ok: bool) -> None:
        """Called once per accepted tightening edge. Pickup and manual results never enter here."""
        if self.closed:
            return
        if not binding or binding is not self.current or binding.action != 2 or self.pending:
            self.unbound = True
            self.pending = None
            self._update("stale", "拧紧请求未匹配到唯一的钉号，需核对")
            return
        result = result or {}
        self.pending = {
            "point": binding.point,
            "seq": len(self.attempts) + 1,  # local attempt order only
            "ok": bool(ok and result.get("ok")),
            "torque": result.get("torque"),
            "target": result.get("target_torque"),
            "angle": result.get("angle"),
            "result": (result.get("result") if ok or not result.get("ok") else None) or "结果待核对",
        }
        self.attempts.append(self.pending)
        self._update("running", "已收到电批结果，等待机器人反馈拧完")
