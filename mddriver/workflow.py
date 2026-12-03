"""Coordinate program starts and AGV navigation on the same equipment."""

from dataclasses import dataclass

from .agv import AgvRejected, AgvStatus
from .config import WriteItem, io_index_to_address
from .programs import Program
from .robot import RobotStatus, StartRejected

IDLE_PROGRAM = 1
ACTIVE_NAVIGATION = {1, 2, 3}
TERMINAL_NAVIGATION = {4, 5, 6}


class WorkflowUnknown(Exception):
    """A prerequisite command may have executed without confirmation."""


@dataclass
class Navigation:
    source: str
    target: str
    active_seen: bool = False
    cancelled: bool = False


class Workflow:
    def __init__(self) -> None:
        self.idle_connection: tuple[int, int] | None = None
        self.navigation: Navigation | None = None
        self.needs_calibration = False
        self.calibration_run: tuple[int, int] | None = None
        self.last_run: tuple[int, int] | None = None
        self.vehicle_position: tuple[str, str, str] | None = None

    def observe_vehicle(self, vehicle: AgvStatus) -> None:
        station = vehicle.pose["current_station"]
        position = (vehicle.info["amr_id"], vehicle.info["current_map"], station)
        nav = vehicle.navigation
        moving = not vehicle.speed["is_stop"] or nav["task_status"] in ACTIVE_NAVIGATION
        if (
            moving
            or (self.vehicle_position is None and nav["task_status"] in TERMINAL_NAVIGATION)
            or (self.vehicle_position is not None and self.vehicle_position != position)
        ):
            self.needs_calibration = True
            self.calibration_run = None
            if self.navigation is None:
                self.idle_connection = None
        self.vehicle_position = position

        trip = self.navigation
        if trip is not None and nav["target_id"] == trip.target:
            if nav["task_status"] in ACTIVE_NAVIGATION:
                trip.active_seen = True
            arrived = nav["task_status"] == 4 and station == trip.target != trip.source
            if (
                not moving
                and nav["task_status"] in TERMINAL_NAVIGATION
                and (trip.active_seen or arrived)
            ):
                self.navigation = None

    def require_vehicle_ready(self, vehicle: AgvStatus) -> None:
        self.observe_vehicle(vehicle)
        if vehicle.emergency["active"]:
            raise AgvRejected("AGV 急停已激活")
        if (
            self.navigation is not None
            or vehicle.navigation["task_status"] not in {0, *TERMINAL_NAVIGATION}
            or not vehicle.speed["is_stop"]
        ):
            raise AgvRejected("AGV 未确认停止，或仍有未结束的导航任务")
        if vehicle.location_status not in {1, 3}:
            raise AgvRejected("AGV 定位未确认")

    def prepare_program(
        self,
        program: Program,
        int2: int | None,
        robot: RobotStatus,
        vehicle: AgvStatus,
        robot_connection: int,
    ) -> tuple[WriteItem, ...]:
        self.require_vehicle_ready(vehicle)
        station = vehicle.pose["current_station"]
        if program.station is not None and station != program.station:
            raise StartRejected(f"此程序要求 AGV 在 {program.station}，当前位置为 {station or '未知'}")

        if self.calibration_run is not None and not robot.running:
            if self.calibration_run == (robot_connection, robot.plan_id) and self._ready(robot):
                self.needs_calibration = False
            self.calibration_run = None

        bool12 = WriteItem("bool", io_index_to_address("bool", 12), self.needs_calibration)
        if int2 is None:
            return (bool12,)
        return (WriteItem("int", io_index_to_address("int", 2), int2), bool12)

    def require_robot_idle(self, robot: RobotStatus, connection: int) -> None:
        if not robot.safety_ok or not robot.remote or robot.fault:
            raise StartRejected("机械臂急停、远程模式或故障反馈不允许执行动作")
        if robot.running or robot.paused:
            raise StartRejected("上一个机械臂动作尚未完成")
        if self.last_run is not None and self.last_run[0] == connection:
            if robot.plan_id != self.last_run[1] or not self._ready(robot):
                raise StartRejected("上一个机械臂动作完成反馈未确认")

    @staticmethod
    def _ready(robot: RobotStatus) -> bool:
        return (
            robot.safety_ok and robot.remote and robot.motor and robot.request
            and not (robot.running or robot.paused or robot.fault)
        )

    def record_start(self, program_id: int, outcome: str, connection: tuple[int, int]) -> None:
        if outcome == "started":
            self.last_run = (connection[0], program_id)
            self.idle_connection = connection if program_id == IDLE_PROGRAM else None
            if self.needs_calibration:
                self.calibration_run = (connection[0], program_id)
        elif outcome == "unknown":
            self.idle_connection = None
            self.calibration_run = None

    def prepare_navigation(
        self,
        robot: RobotStatus,
        vehicle: AgvStatus,
        connection: tuple[int, int],
    ) -> str:
        self.require_vehicle_ready(vehicle)
        if (
            self.idle_connection != connection
            or robot.plan_id != IDLE_PROGRAM
            or not self._ready(robot)
        ):
            raise StartRejected("移动 AGV 前须先启动程序 1（IDLE），并等待机械臂结束且请求下一程序")
        return vehicle.pose["current_station"]

    def prepare_resume(self, robot: RobotStatus, vehicle: AgvStatus) -> None:
        self.observe_vehicle(vehicle)
        if (
            self.navigation is None
            or vehicle.navigation["task_status"] != 3
            or vehicle.navigation["target_id"] != self.navigation.target
            or vehicle.emergency["active"]
            or robot.plan_id != IDLE_PROGRAM
            or not self._ready(robot)
        ):
            raise AgvRejected("恢复导航需要当前 API 下发的暂停任务，以及机械臂 IDLE 状态")

    def record_navigation(self, source: str, target: str, status: dict | None) -> Navigation:
        self.idle_connection = None
        self.needs_calibration = True
        self.calibration_run = None
        trip = self.navigation = Navigation(source, target)
        if status is not None:
            self.observe_vehicle(AgvStatus(**status))
        return trip

    def record_cancel(self) -> None:
        if self.navigation is not None:
            self.navigation.cancelled = True
            self.navigation = None
