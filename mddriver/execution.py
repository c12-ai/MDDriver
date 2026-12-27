"""Shared device execution for direct commands and queued tasks."""

from __future__ import annotations

from time import monotonic, sleep
from typing import TYPE_CHECKING

from .agv import AgvDispatchUnknown, AgvRejected, AgvStatus
from .job_progress import PROGRAMS as PROGRESS_PROGRAMS, JobProgress
from .programs import ASSEMBLY_PROGRAMS, PROGRAMS, validate_int3, validate_program
from .robot import RobotController, RobotStatus, StartRejected
from .startup_diagnostics import record_startup
from .workflow import (
    ACTIVE_NAVIGATION,
    ASSEMBLY_IDLE_PROGRAM,
    IDLE_PROGRAM,
    Navigation,
    ProgramStopped,
    WorkflowUnknown,
)

if TYPE_CHECKING:
    from .web import Connection, MDDriverRuntime


class WorkflowExecution:
    server: MDDriverRuntime
    _robot_stop_count: int | None = None
    _task_id: str | None = None

    def _check_execution_open(self) -> None:
        pass

    def _task_progress(self, message: str) -> None:
        pass

    def _check_tool_idle(self) -> None:
        tool = self.server.e350
        if tool and tool.motion_blocked():
            raise StartRejected("电批操作、握手未结束或停止未确认")

    def _execute_program(
        self, program_id: object, int2: object, int3: object = None, *, force_calibration: bool = False
    ) -> dict:
        workflow = self.server.workflow
        assert workflow is not None
        program, validated_int2 = validate_program(program_id, int2)
        validated_int3 = validate_int3(program, int3)
        assert type(program_id) is int
        self._require_start_connection(self.server.connection)
        vehicle = self._preflight_vehicle(f"程序 {program_id} 预检")
        robot = self._workflow_robot_status()
        workflow.require_vehicle_ready(vehicle)
        workflow.require_robot_stopped(robot)
        navigation = None
        if program.station is not None and vehicle.pose["current_station"] != program.station:
            navigation, trip = self._move_managed(
                (program.station,),
                {},
                vehicle,
                robot,
                idle_program=ASSEMBLY_IDLE_PROGRAM if program_id in ASSEMBLY_PROGRAMS else IDLE_PROGRAM,
            )
            self._wait_for_arrival(trip)
        self._task_progress(f"正在下发程序 {program_id}")
        result = self._run_program(program_id, validated_int2, validated_int3, force_calibration=force_calibration)
        if navigation is not None:
            result["navigation"] = navigation
        return result

    def _execute_navigation(
        self,
        targets: tuple[str, ...],
        payload: dict,
        *,
        allow_same_station: bool = False,
        idle_program: int | None = IDLE_PROGRAM,
    ) -> tuple[dict, Navigation | None]:
        vehicle = self._preflight_vehicle("导航预检")
        robot = self._workflow_robot_status()
        if targets == (vehicle.pose["current_station"],):
            if not allow_same_station:
                raise ValueError("AGV 已在目标站点")
            workflow = self.server.workflow
            assert workflow is not None
            workflow.require_vehicle_ready(vehicle)
            workflow.require_robot_stopped(robot)
            return {"outcome": "completed", "message": f"AGV 已在 {targets[0]} 并停稳"}, None
        return self._move_managed(targets, payload, vehicle, robot, idle_program=idle_program)

    def _wait_for_previous_task(self) -> None:
        workflow = self.server.workflow
        assert workflow is not None
        deadline = monotonic() + 300
        while True:
            self._check_execution_open()
            robot = self._workflow_robot_status()
            vehicle = self._workflow_agv_status()
            workflow.observe_vehicle(vehicle)
            if not robot.safety_ok or not robot.remote or robot.fault or vehicle.emergency["active"]:
                raise StartRejected("设备当前安全或远程状态不允许执行队列")
            if workflow.navigation is not None and workflow.navigation.timed_out:
                raise AgvRejected("上次 AGV 导航超时，请核对设备状态并点击「清空任务并恢复」")
            moving = (
                robot.running
                or robot.paused
                or workflow.navigation is not None
                or not vehicle.speed["is_stop"]
                or vehicle.navigation["task_status"] in ACTIVE_NAVIGATION
            )
            if not moving:
                workflow.require_robot_stopped(robot)
                workflow.require_vehicle_ready(vehicle)
                return
            self._task_progress("等待上一个任务完成")
            if monotonic() >= deadline:
                workflow.log_vehicle("等待上一个任务完成超时", vehicle)
                raise TimeoutError("等待上一个任务完成超时")
            sleep(0.5)

    def _wait_for_program_completion(self, program_id: int) -> None:
        workflow = self.server.workflow
        assert workflow is not None
        self._task_progress(f"程序 {program_id} 已启动，等待完成反馈")
        try:
            timeout = 1000 if program_id in ASSEMBLY_PROGRAMS else 300
            self._wait_until_program_stops(f"程序 {program_id}", timeout)
        except Exception:
            workflow.invalidate_completion()
            raise

    def _require_start_connection(self, connection: Connection) -> RobotController:
        if connection.controller is None or not connection.session_connected:
            raise StartRejected("请先连接机械臂")
        if connection.blocked_reason is not None:
            raise StartRejected(connection.blocked_reason)
        return connection.controller

    def _run_program(
        self, program_id: int, int2: int | None, int3: int | None = None, *, force_calibration: bool = False
    ) -> dict:
        workflow = self.server.workflow
        assert workflow is not None
        self._check_execution_open()
        connection = self.server.connection
        controller = self._require_start_connection(connection)
        vehicle = self._preflight_vehicle(f"程序 {program_id} 下发前")
        with self.server.operation:
            self._check_tool_idle()
            self._check_robot_stop(controller)
            self._robot_stop_count = controller.stop_count
            robot = controller.read_status()
            workflow.require_robot_stopped(robot)
            if force_calibration:
                workflow.force_calibration()
            # Internal plan 18 uses the IDLE routes and is not a public task.
            program = PROGRAMS[IDLE_PROGRAM if program_id == ASSEMBLY_IDLE_PROGRAM else program_id]
            routes = workflow.prepare_program(program, int2, robot, vehicle, connection.id, int3)
            connection.feedback.save(None)
            track = self.server.progress_enabled and program_id in PROGRESS_PROGRAMS
            baseline = controller.read_job_progress(program_id) if track else None
            started_at = monotonic()
            result = controller.start(routes=routes, plan_id=program_id)
            elapsed_ms = round((monotonic() - started_at) * 1000)
            workflow.record_start(program_id, result["outcome"], self._workflow_connection())
            if self.server.progress_enabled and result["outcome"] == "started":
                if track:
                    # A safe stop alone cannot confirm calibration for these programs.
                    workflow.calibration_connection = None
                self.server.progress_connection = connection.id
                self.server.progress = (
                    JobProgress(
                        program_id,
                        self._task_id,
                        baseline,
                        self.server.publish_queue,
                        calibration_required=bool(routes[-1].value),
                        driver_state=self.server.e350.progress_state if self.server.e350 else None,
                    )
                    if track
                    else None
                )
                self.server.publish_queue()
        result.update(program_id=program_id, int2=int2, int3=int3, bool12=routes[-1].value)
        diagnostic = record_startup(controller.config, program_id, robot, result, elapsed_ms)
        if result["outcome"] == "unknown":
            self.server.startup_failure = diagnostic
        return result

    def _workflow_connection(self) -> tuple[int, int]:
        return self.server.connection.id, self.server.agv_connection.id

    def _wait_for_idle(self) -> RobotStatus:
        return self._wait_until_program_stops("IDLE", 120)

    def _wait_until_program_stops(self, label: str, timeout: float) -> RobotStatus:
        previous_sample = monotonic()
        deadline = previous_sample + timeout
        paused = False
        while True:
            self._check_execution_open()
            try:
                robot = self._workflow_robot_status()
            except ProgramStopped:
                raise
            except StartRejected as exc:
                raise WorkflowUnknown(str(exc)) from exc
            if not robot.safety_ok or not robot.remote or robot.fault:
                raise WorkflowUnknown(f"{label} 执行中出现急停、故障或远程模式变化")
            if robot.paused != paused:
                paused = robot.paused
                message = "已暂停，等待继续或停止" if paused else "已继续，等待完成反馈"
                self._task_progress(f"{label} {message}")
            if not robot.running and not paused:
                return robot
            sampled = monotonic()
            if paused:
                deadline += sampled - previous_sample
            elif sampled >= deadline:
                suffix = "，未下发 AGV 导航" if label == "IDLE" else ""
                raise TimeoutError(
                    f"等待 {label} 完成反馈超时{suffix}。"
                    f"最后反馈 plan_id={robot.plan_id}，running={int(robot.running)}，request={int(robot.request)}，motor={int(robot.motor)}"
                )
            previous_sample = sampled
            sleep(0.2)

    def _wait_for_arrival(self, trip: Navigation, *, program_follows: bool = True) -> None:
        workflow = self.server.workflow
        assert workflow is not None
        self._task_progress(f"等待 AGV 到达 {trip.target}")
        suffix = "，未下发目标机械臂动作" if program_follows else ""
        deadline = monotonic() + 300
        station_mismatch = False
        while True:
            self._check_execution_open()
            vehicle = self._workflow_agv_status()
            workflow.observe_vehicle(vehicle)
            code = vehicle.navigation["task_status"]
            if trip.cancelled or (trip.active_seen and code in {5, 6}):
                raise AgvRejected(f"AGV 导航失败或取消{suffix}")
            if vehicle.emergency["active"]:
                raise AgvRejected(f"AGV 急停已激活{suffix}")
            if workflow.navigation is None and code == 4:
                workflow.require_vehicle_ready(vehicle)
                if vehicle.pose["current_station"] == trip.target:
                    return
                # Pose may have been read just before the navigation status changed to completed.
                if station_mismatch:
                    raise AgvRejected(f"AGV 未确认到达 {trip.target}{suffix}")
                station_mismatch = True
            else:
                station_mismatch = False
            if monotonic() >= deadline:
                trip.timed_out = True
                workflow.log_vehicle("等待到站超时", vehicle)
                raise TimeoutError(f"等待 AGV 到站超时{suffix}，请核对设备状态并点击「清空任务并恢复」")
            sleep(0.5)

    def _move_managed(
        self,
        targets: tuple[str, ...],
        payload: dict,
        vehicle: AgvStatus,
        robot: RobotStatus,
        *,
        idle_program: int | None = IDLE_PROGRAM,
    ) -> tuple[dict, Navigation]:
        workflow = self.server.workflow
        assert workflow is not None
        agv = self.server.agv_connection.controller
        assert agv is not None
        connection = self._workflow_connection()
        workflow.require_robot_stopped(robot)
        workflow.require_vehicle_ready(vehicle)
        source = vehicle.pose["current_station"]
        if payload.get("source_id") not in (None, "", source or "SELF_POSITION"):
            raise ValueError("起始站点与 AGV 实时站点不一致")
        if idle_program is not None and workflow.program_run != (connection, idle_program):
            self._task_progress(f"正在启动机械臂 IDLE（程序 {idle_program}）")
            idle = self._run_program(idle_program, None)
            if idle["outcome"] == "unknown":
                raise WorkflowUnknown(idle["message"])
            if idle["outcome"] != "started":
                raise StartRejected(idle["message"])
            self._task_progress(f"等待机械臂 IDLE 完成（程序 {idle_program}）")
            try:
                self._wait_for_idle()
            except Exception:
                workflow.invalidate_completion()
                raise

        self._task_progress(f"正在下发 AGV 导航至 {targets[-1]}")
        self._check_execution_open()
        with self.server.agv_operation:
            fresh = agv.read_status()
            robot = self._workflow_robot_status()
            self._check_tool_idle()
            if workflow.prepare_navigation(robot, fresh, connection, idle_program=idle_program) != source:
                raise AgvRejected("准备导航期间 AGV 站点发生变化")
            try:
                result = agv.navigate(
                    targets,
                    source_id=source,
                    max_speed=payload.get("max_speed"),
                    angle=payload.get("angle"),
                    method=payload.get("method"),
                )
            except AgvDispatchUnknown:
                workflow.record_navigation(source, targets[-1], connection, None)
                raise
            trip = workflow.record_navigation(source, targets[-1], connection, result.get("status"))
        return result, trip

    def _preflight_vehicle(self, stage: str) -> AgvStatus:
        workflow = self.server.workflow
        assert workflow is not None
        connections = self._workflow_connection()
        vehicle = self._workflow_agv_status()
        if vehicle.speed["is_stop"]:
            return vehicle

        # Preserve movement invalidation even when the stop flag recovers.
        workflow.observe_vehicle(vehicle)

        def read_next(delay: float) -> AgvStatus:
            sleep(delay)
            self._check_execution_open()
            fresh = self._workflow_agv_status()
            if self._workflow_connection() != connections:
                raise AgvRejected("AGV 停稳复核期间设备连接变化")
            workflow.observe_vehicle(fresh)
            return fresh

        return workflow.recheck_vehicle_stop(stage, vehicle, read_next)

    def _workflow_agv_status(self) -> AgvStatus:
        connection = self.server.agv_connection
        if connection.controller is None or not connection.session_connected:
            raise AgvRejected("流程操作前请先连接 AGV")
        with self.server.agv_operation:
            return connection.controller.read_status()

    def _workflow_robot_status(self) -> RobotStatus:
        connection = self.server.connection
        controller = connection.controller
        if controller is None or not connection.session_connected:
            raise StartRejected("流程操作前请先连接机械臂")
        with self.server.operation:
            self._check_robot_stop(controller)
            if controller.blocked_reason is not None:
                raise StartRejected(controller.blocked_reason)
            robot = controller.read_status()
            self.server.observe_job(robot)
            return robot

    def _check_robot_stop(self, controller: RobotController) -> None:
        if self._robot_stop_count is not None and controller.stop_count != self._robot_stop_count:
            raise ProgramStopped("机械臂程序已停止，任务已取消")
