"""Shared device execution for direct commands and queued tasks."""

from __future__ import annotations

from time import monotonic, sleep
from typing import TYPE_CHECKING

from .agv import AgvDispatchUnknown, AgvRejected, AgvStatus
from .programs import PROGRAMS, validate_program
from .robot import RobotController, RobotStatus, StartRejected
from .workflow import ACTIVE_NAVIGATION, IDLE_PROGRAM, Navigation, WorkflowUnknown

if TYPE_CHECKING:
    from .web import Connection, WebServer


class WorkflowExecution:
    server: WebServer

    def _check_execution_open(self) -> None:
        pass

    def _execute_program(self, program_id: int, int2: int | None) -> dict:
        workflow = self.server.workflow
        assert workflow is not None
        program = validate_program(program_id, int2)
        self._require_start_connection(self.server.connection)
        vehicle = self._workflow_agv_status()
        robot = self._workflow_robot_status()
        workflow.require_vehicle_ready(vehicle)
        workflow.require_robot_idle(robot, self.server.connection.id)
        navigation = None
        if program.station is not None and vehicle.pose["current_station"] != program.station:
            navigation, trip = self._move_managed((program.station,), {}, vehicle, robot)
            self._wait_for_arrival(trip)
        self._task_progress(f"正在下发程序 {program_id}")
        result = self._run_program(program_id, int2)
        if navigation is not None:
            result["navigation"] = navigation
        return result

    def _execute_navigation(
        self, targets: tuple[str, ...], payload: dict, *, allow_same_station: bool = False,
    ) -> tuple[dict, Navigation | None]:
        vehicle = self._workflow_agv_status()
        robot = self._workflow_robot_status()
        if targets == (vehicle.pose["current_station"],):
            if not allow_same_station:
                raise ValueError("AGV 已在目标站点")
            workflow = self.server.workflow
            assert workflow is not None
            workflow.require_vehicle_ready(vehicle)
            workflow.require_robot_idle(robot, self.server.connection.id)
            return {"outcome": "completed", "message": f"AGV 已在 {targets[0]} 并停稳"}, None
        return self._move_managed(targets, payload, vehicle, robot)

    def _wait_for_previous_task(self) -> None:
        workflow = self.server.workflow
        assert workflow is not None
        deadline = monotonic() + 300
        while True:
            self._check_execution_open()
            robot = self._workflow_robot_status()
            vehicle = self._workflow_agv_status()
            workflow.observe_vehicle(vehicle)
            if (
                not robot.safety_ok or not robot.remote or robot.fault
                or vehicle.emergency["active"]
            ):
                raise StartRejected("设备当前安全或远程状态不允许执行队列")
            moving = (
                robot.running or robot.paused or workflow.navigation is not None
                or not vehicle.speed["is_stop"] or vehicle.navigation["task_status"] in ACTIVE_NAVIGATION
            )
            if not moving:
                workflow.require_robot_idle(robot, self.server.connection.id)
                workflow.require_vehicle_ready(vehicle)
                return
            self._task_progress("等待上一个任务完成")
            if monotonic() >= deadline:
                raise TimeoutError("等待上一个任务完成超时")
            sleep(0.5)

    def _wait_for_program_completion(self, program_id: int) -> None:
        workflow = self.server.workflow
        assert workflow is not None
        self._task_progress(f"程序 {program_id} 已启动，等待完成反馈")
        deadline = monotonic() + 300
        while True:
            self._check_execution_open()
            robot = self._workflow_robot_status()
            if not robot.safety_ok or not robot.remote or robot.paused or robot.fault:
                raise WorkflowUnknown(f"程序 {program_id} 运行中出现急停、故障、暂停或远程模式变化")
            if robot.plan_id != program_id:
                raise WorkflowUnknown(f"程序 {program_id} 的工程回读已变为 {robot.plan_id}")
            if workflow._ready(robot):
                return
            if monotonic() >= deadline:
                raise TimeoutError(f"等待程序 {program_id} 完成反馈超时")
            sleep(0.2)

    def _require_start_connection(self, connection: Connection) -> RobotController:
        if connection.controller is None or not connection.session_connected:
            raise StartRejected("请先连接机械臂")
        if connection.blocked_reason is not None:
            raise StartRejected(connection.blocked_reason)
        return connection.controller

    def _run_program(self, program_id: int, int2: int | None) -> dict:
        workflow = self.server.workflow
        assert workflow is not None
        self._check_execution_open()
        connection = self.server.connection
        controller = self._require_start_connection(connection)
        vehicle = self._workflow_agv_status()
        with self.server.operation:
            robot = controller.read_status()
            workflow.require_robot_idle(robot, connection.id)
            routes = workflow.prepare_program(PROGRAMS[program_id], int2, robot, vehicle, connection.id)
            connection.feedback.save(None)
            result = controller.start(routes=routes, plan_id=program_id)
        workflow.record_start(program_id, result["outcome"], self._workflow_connection())
        result.update(program_id=program_id, int2=int2, bool12=routes[-1].value)
        return result

    def _workflow_connection(self) -> tuple[int, int]:
        return self.server.connection.id, self.server.agv_connection.id

    def _wait_for_idle(self) -> RobotStatus:
        deadline = monotonic() + 120
        while True:
            self._check_execution_open()
            robot = self._workflow_robot_status()
            if not robot.safety_ok or not robot.remote or robot.paused or robot.fault:
                raise StartRejected("IDLE 执行中出现急停、故障、暂停或远程模式变化")
            if robot.plan_id == IDLE_PROGRAM and robot.request and robot.motor and not robot.running:
                return robot
            if monotonic() >= deadline:
                raise TimeoutError(
                    "等待 IDLE 完成超时，未下发 AGV 导航。"
                    f"最后反馈 plan_id={robot.plan_id}，running={int(robot.running)}，"
                    f"request={int(robot.request)}，motor={int(robot.motor)}"
                )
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
                raise TimeoutError(f"等待 AGV 到站超时{suffix}")
            sleep(0.5)

    def _move_managed(
        self, targets: tuple[str, ...], payload: dict, vehicle: AgvStatus, robot: RobotStatus
    ) -> tuple[dict, Navigation]:
        workflow = self.server.workflow
        assert workflow is not None
        agv = self.server.agv_connection.controller
        assert agv is not None
        robot_connection, _ = connection = self._workflow_connection()
        workflow.require_robot_idle(robot, robot_connection)
        workflow.require_vehicle_ready(vehicle)
        source = vehicle.pose["current_station"]
        if payload.get("source_id") not in (None, "", source or "SELF_POSITION"):
            raise ValueError("起始站点与 AGV 实时站点不一致")
        if workflow.idle_connection != connection:
            self._task_progress("正在启动机械臂 IDLE")
            idle = self._run_program(IDLE_PROGRAM, None)
            if idle["outcome"] == "unknown":
                raise WorkflowUnknown(idle["message"])
            if idle["outcome"] != "started":
                raise StartRejected(idle["message"])
            self._task_progress("等待机械臂 IDLE 完成")
            robot = self._wait_for_idle()

        self._task_progress(f"正在下发 AGV 导航至 {targets[-1]}")
        self._check_execution_open()
        with self.server.agv_operation:
            fresh = agv.read_status()
            if workflow.prepare_navigation(robot, fresh, connection) != source:
                raise AgvRejected("准备导航期间 AGV 站点发生变化")
            try:
                result = agv.navigate(
                    targets, source_id=source, max_speed=payload.get("max_speed"),
                    angle=payload.get("angle"), method=payload.get("method"),
                )
            except AgvDispatchUnknown:
                workflow.record_navigation(source, targets[-1], None)
                raise
            trip = workflow.record_navigation(source, targets[-1], result.get("status"))
        return result, trip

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
        if controller.blocked_reason is not None:
            raise StartRejected(controller.blocked_reason)
        with self.server.operation:
            return controller.read_status()
