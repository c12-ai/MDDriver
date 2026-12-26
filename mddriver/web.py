import logging
import os
import socket
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from http import HTTPStatus
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from secrets import randbits
from threading import Event, Lock, Thread
from time import monotonic, time
from urllib.parse import parse_qs

from .agv import (
    AgvConfig,
    AgvController,
    AgvDispatchUnknown,
    AgvError,
    AgvRejected,
    AgvStatus,
    parse_agv_connection,
    parse_agv_settings,
    parse_target_stations,
    sdk_available,
    validate_navigation_options,
)
from .cameras import CameraHubProtocol, PreviewGate
from .config import (
    OUTPUT_INT_BASE,
    STATUS_REGISTER_COUNT,
    RobotConfig,
    is_route_value,
    parse_robot_connection,
    parse_robot_settings,
    parse_route_items,
    parse_write_item,
)
from .endpoints import save_endpoint
from .events import EventBus
from .execution import WorkflowExecution
from .modbus import ModbusError
from .programs import HOME_STATION, PLATES, PROGRAMS
from .robot import RobotController, RobotControlUnknown, RobotStatus, StartRejected
from .task_queue import QueueConflict, TaskQueue
from .vision import VisionCoordinator
from .webhook_store import Outbox
from .webhooks import Webhooks
from .workflow import Workflow, WorkflowUnknown

STATIC = Path(__file__).with_name("static")
LOG = logging.getLogger(__name__)
FEEDBACK_INTERVAL = 1.0
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
TASK_ASSETS = {
    "/tasks": ("tasks.html", "text/html; charset=utf-8"),
    "/styles.css": ASSETS["/styles.css"],
    "/tasks.css": ("tasks.css", "text/css; charset=utf-8"),
    "/tasks.js": ("tasks.js", "text/javascript; charset=utf-8"),
    "/e350.js": ("e350.js", "text/javascript; charset=utf-8"),
}
ROBOT_POST = {
    "/api/start",
    "/api/write",
    "/api/programs/start",
    "/api/connection",
    "/api/connection/save",
    "/api/settings",
    "/api/disconnect",
    "/api/robot/control",
}
AGV_POST = {"/api/agv/connection/save", "/api/agv/connection", "/api/agv/settings", "/api/agv/disconnect", "/api/agv/navigate", "/api/agv/control"}
AGV_NAVIGATION_CONTROLS = ("pause", "resume", "cancel")
DIRECT_TASKS = {"/api/programs/start", "/api/agv/navigate"}
TASK_SUBMISSIONS = {"/api/tasks": "task_update", "/api/tasks/program-15": "program_15_update"}
QUEUE_POST = {
    *TASK_SUBMISSIONS,
    "/api/tasks/reorder",
    "/api/tasks/cancel",
    "/api/tasks/pause",
    "/api/tasks/resume",
    "/api/tasks/recover",
}
PREVIEW_STATE = "/api/preview/state"


@dataclass(frozen=True)
class TaskReport:
    path: str
    message: str
    http_status: int | None = None
    outcome: str | None = None


@dataclass
class FeedbackSample:
    status: dict | None = None
    sampled_at: float | None = None
    next_poll: float = 0.0
    error: str | None = None

    def save(self, status: dict | None, *, error: str | None = None) -> None:
        self.status = status
        self.error = error
        self.sampled_at = time() if status is not None else None
        self.next_poll = monotonic() + FEEDBACK_INTERVAL

    def for_request(self, include_plan_id: bool) -> dict | None:
        if self.status is None or self.status["plan_id"] is None:
            return None if include_plan_id else self.status
        if include_plan_id:
            return self.status
        registers = {k: v for k, v in self.status["registers"].items() if k < OUTPUT_INT_BASE}
        return {**self.status, "registers": registers, "plan_id": None}


@dataclass(frozen=True)
class Connection:
    id: int
    controller: RobotController | None
    allow_start: bool
    feedback: FeedbackSample = field(default_factory=FeedbackSample)

    @property
    def session_connected(self) -> bool:
        return self.controller is not None and self.controller.session_open

    @property
    def reconfiguration_locked(self) -> bool:
        return self.controller is not None and (not self.allow_start or self.controller.blocked_reason is not None)

    @property
    def blocked_reason(self) -> str | None:
        if self.controller is None:
            return "请先填写机器人 IP 并连接"
        if not self.allow_start:
            return "当前为真机只读模式。确认现场映射后才可启用启动。"
        if self.controller.blocked_reason:
            return self.controller.blocked_reason
        return self.controller.config.control_blocked_reason

    def settings(self, *, can_configure: bool) -> dict:
        controller = self.controller
        connected = controller is not None
        config = controller.config if controller is not None else RobotConfig()
        blocked_reason = self.blocked_reason
        return {
            "connection_id": self.id,
            "can_configure": can_configure,
            "can_reconfigure": can_configure and not self.reconfiguration_locked,
            "mode": "robot" if connected else "disconnected",
            "session_connected": self.session_connected,
            "supports_register_io": True,
            "supports_status_poll": True,
            "status_register_count": STATUS_REGISTER_COUNT,
            "supports_coil_status": False,
            "supports_single_coil_control": False,
            "endpoint": config.endpoint if connected else "",
            "host": config.host if connected else "",
            "port": config.port,
            "unit_id": config.unit_id,
            "plan_id": config.plan_id,
            "input_int_base": config.input_int_base,
            "route_index": config.route_index,
            "route_address": config.route_address,
            "inputs": asdict(config.inputs),
            "outputs": asdict(config.outputs),
            "control_addresses": config.control_addresses,
            "exclusive_control_word": config.exclusive_control_word,
            "start_allowed": blocked_reason is None,
            "manual_write_allowed": (
                self.controller is not None and self.allow_start and self.controller.blocked_reason is None
            ),
            "blocked_reason": blocked_reason,
        }


@dataclass(frozen=True)
class AgvConnection:
    id: int
    controller: AgvController | None
    feedback: FeedbackSample = field(default_factory=FeedbackSample)

    @property
    def session_connected(self) -> bool:
        return self.controller is not None and self.controller.session_open

    @property
    def blocked_reason(self) -> str | None:
        if not sdk_available() and (self.controller is None or self.controller._client_factory is None):
            return "未安装 flexiv_amr SDK（请使用 Python 3.12 并安装对应平台 wheel）"
        if self.controller is None:
            return "请先填写 AGV IP 并连接"
        return None

    def settings(self, *, can_configure: bool) -> dict:
        controller = self.controller
        connected = controller is not None
        config = controller.config if controller is not None else AgvConfig()
        blocked_reason = self.blocked_reason
        return {
            "connection_id": self.id,
            "sdk_available": sdk_available()
            or (self.controller is not None and self.controller._client_factory is not None),
            "can_configure": can_configure,
            "mode": "agv" if connected else "disconnected",
            "session_connected": self.session_connected,
            "supports_status_poll": True,
            "endpoint": config.endpoint if connected else "",
            "host": config.host if connected else "",
            "status_port": config.status_port,
            "control_port": config.control_port,
            "navigation_port": config.navigation_port,
            "config_port": config.config_port,
            "operation_port": config.operation_port,
            "connect_timeout_ms": config.connect_timeout_ms,
            "send_timeout_ms": config.send_timeout_ms,
            "recv_timeout_ms": config.recv_timeout_ms,
            "stations": list(config.stations),
            "blocked_reason": blocked_reason,
        }


class MDDriverRuntime:
    """Device state shared by every request of one process: robot, AGV, cameras, workflow and task queue."""

    def __init__(
        self,
        controller: RobotController | None = None,
        *,
        allow_start: bool = False,
        can_configure: bool = True,
        agv_controller: AgvController | None = None,
        can_configure_agv: bool = True,
        managed: bool = False,
        robot_path: Path | None = None,
        agv_path: Path | None = None,
        listen: str = "127.0.0.1",
        lan_network: IPv4Network | None = None,
        camera_hub: CameraHubProtocol | None = None,
        preview_gate: PreviewGate | None = None,
        webhook_config: Path | None = None,
        request_db: Path | None = None,
        e350_config: Path | None = None,
    ):
        if lan_network is not None and (not managed or IPv4Address(listen) not in lan_network):
            raise ValueError("局域网监听需要启用流程联锁，且监听地址须属于指定网段")
        if lan_network is None and not (listen == "127.0.0.1" or (managed and listen == "0.0.0.0")):
            raise ValueError("指定局域网地址时须配置访问网段，全部接口监听须启用流程 API")
        self.listen = listen
        self.managed = managed
        forward_port = os.getenv("MDDRIVER_LOOPBACK_PORT") if managed else None
        self.loopback_port = int(forward_port) if forward_port else None
        if self.loopback_port is not None and not 1 <= self.loopback_port <= 65535:
            raise ValueError("MDDRIVER_LOOPBACK_PORT 必须为 1–65535")
        self.robot_path = robot_path if managed and can_configure else None
        self.agv_path = agv_path if managed and can_configure_agv else None
        self.lan_network = lan_network
        self.camera_hub = camera_hub
        self.events = EventBus()
        self.shutdown_event = Event()
        self.preview_gate = preview_gate or PreviewGate()
        self.preview_gate.on_change = self.publish_preview
        if not managed and (webhook_config or e350_config or request_db):
            raise ValueError("Webhook、任务登记和 E350 需要 --managed-api")
        if request_db and webhook_config:
            raise ValueError("已启用回调时，任务登记共用回调数据库，请勿指定 --request-db")
        self.webhooks = Webhooks(webhook_config) if webhook_config else None
        self.request_store = self.webhooks.store if self.webhooks else Outbox(request_db) if request_db else None
        self.e350 = None
        if managed:
            from .e350.service import E350Service

            try:
                self.e350 = E350Service(e350_config)
            except Exception:
                if self.webhooks:
                    self.webhooks.close()
                elif self.request_store:
                    self.request_store.close()
                raise
        self.vision = VisionCoordinator(self._publish_vision, self.webhooks) if managed else None
        self.workflow = Workflow() if managed else None
        self.workflow_command = Lock()
        self.startup_failure: dict | None = None
        self._task_report: TaskReport | None = None
        self.task_queue: TaskQueue | None = None
        self._stop_robot_keepalive = Event()
        self._robot_keepalive_thread: Thread | None = None
        self._closed = False
        self.connection = Connection(randbits(48), controller, allow_start)
        self.can_configure = can_configure
        self.operation = Lock()
        self.poll_in_progress = Event()
        self.command_pending = Lock()

        self.agv_connection = AgvConnection(randbits(48), agv_controller)
        self.can_configure_agv = can_configure_agv
        self.agv_operation = Lock()
        self.agv_poll_in_progress = Event()
        self.agv_command_pending = Lock()
        if managed:
            self.task_queue = TaskQueue(self)
            self._robot_keepalive_thread = Thread(
                target=self._keep_robot_session, name="mddriver-modbus-keepalive", daemon=True
            )
            self._robot_keepalive_thread.start()

    # ---- request checks shared by the HTTP layer
    def allowed_host(self, client_ip: str, hosts: list[str], local_ip: str, port: int) -> str | None:
        suffix = "" if port == 80 else f":{port}"
        listen = self.listen
        network = self.lan_network
        if network is not None:
            try:
                if IPv4Address(client_ip) not in network:
                    return None
            except ValueError:
                return None
        if listen == "0.0.0.0":
            listen = local_ip
        allowed = (f"{listen}{suffix}",)
        if network is None and listen == "127.0.0.1":
            allowed += (f"localhost{suffix}",)
            # An SSH tunnel can use a different local port. Never accept its Host from a LAN peer.
            if self.loopback_port and client_ip == local_ip == "127.0.0.1":
                allowed += (f"127.0.0.1:{self.loopback_port}",)
        if len(hosts) == 1 and hosts[0] in allowed:
            return hosts[0]
        return None

    def client_allowed(self, client_ip: str) -> bool:
        network = self.lan_network
        if network is None:
            return True
        try:
            return IPv4Address(client_ip) in network
        except ValueError:
            return False

    def robot_error_payload(self, message: str, *, outcome: str = "rejected") -> dict:
        connection = self.connection
        return {
            "ok": False,
            "message": message,
            "outcome": outcome,
            "steps": [],
            "connection_id": connection.id,
            "session_connected": connection.session_connected,
        }

    # ---- task report (published to event streams whenever it changes)
    @property
    def task_report(self) -> "TaskReport | None":
        return self._task_report

    @task_report.setter
    def task_report(self, report: "TaskReport | None") -> None:
        self._task_report = report
        self.publish_task_report()

    # ---- event publishing
    def publish_queue(self) -> None:
        queue = self.task_queue
        if queue is not None:
            self.events.publish("queue", queue.view())

    def publish_preview(self) -> None:
        self.events.publish("preview", {"ok": True, **self.preview_gate.state(self.camera_hub)})

    def publish_robot(self) -> None:
        self.events.publish("robot", self.robot_push())

    def publish_agv(self) -> None:
        self.events.publish("agv", self.agv_push())

    def publish_task_report(self) -> None:
        report = self._task_report
        self.events.publish("task_report", {"task": asdict(report) if report is not None else None})

    def _publish_vision(self, view: dict) -> None:
        self.events.publish("vision_task", view)

    def endpoint_config(self, connection: Connection | AgvConnection) -> dict:
        if isinstance(connection, AgvConnection):
            config = connection.settings(can_configure=self.can_configure_agv)
            config["can_save_endpoint"] = self.agv_path is not None
        else:
            config = connection.settings(can_configure=self.can_configure)
            config["can_save_endpoint"] = self.robot_path is not None
            if self.workflow is not None:
                config.update(manual_write_allowed=False, program_api=True)
                locked = connection.controller is not None and connection.controller.blocked_reason is not None
                config["control_locked"] = locked
                config["startup_failure"] = self.startup_failure if locked else None
        return config

    def robot_push(self) -> dict:
        connection = self.connection
        config = self.endpoint_config(connection)
        feedback = connection.feedback
        status = feedback.for_request(True) if connection.session_connected else None
        sample = None
        if status is not None:
            sample = {
                "ok": True,
                "connection_id": connection.id,
                "session_connected": connection.session_connected,
                "status": status,
                "sampled_at": feedback.sampled_at,
            }
        return {"config": config, "sample": sample, "error": feedback.error}

    def agv_push(self) -> dict:
        connection = self.agv_connection
        feedback = connection.feedback
        status = feedback.status if connection.session_connected else None
        sample = None
        if status is not None:
            sample = {
                "ok": True,
                "connection_id": connection.id,
                "session_connected": connection.session_connected,
                "status": status,
                "sampled_at": feedback.sampled_at,
            }
        return {
            "config": self.endpoint_config(connection),
            "sample": sample,
            "error": feedback.error,
        }

    def sse_snapshot(self) -> dict:
        queue = self.task_queue
        report = self._task_report
        return {
            "robot": self.robot_push(),
            "agv": self.agv_push(),
            "queue": queue.view() if queue is not None else None,
            "task_report": ({"task": asdict(report) if report is not None else None} if self.workflow else None),
            "preview": {"ok": True, **self.preview_gate.state(self.camera_hub)},
        }

    # ---- background session keep-alive
    def _keep_robot_session(self) -> None:
        delay = FEEDBACK_INTERVAL
        while not self._stop_robot_keepalive.wait(delay):
            delay = self._keep_robot_once()
            self._keep_agv_once()
            if self.e350:
                self.e350.maintain_handshake(self)

    def _keep_robot_once(self) -> float:
        if self.command_pending.locked() or not self.operation.acquire(blocking=False):
            return FEEDBACK_INTERVAL
        try:
            connection = self.connection
            controller = connection.controller
            if controller is None or not connection.session_connected:
                return FEEDBACK_INTERVAL
            remaining = connection.feedback.next_poll - monotonic()
            if remaining > 0:
                return remaining
            self.poll_in_progress.set()
            try:
                connection.feedback.save(asdict(controller.read_status()))
            except ModbusError as exc:
                connection.feedback.save(None, error=str(exc))
                LOG.warning("Modbus 保活读取失败：%s", exc)
            except StartRejected:
                # The controller already owns its session for another operation.
                pass
            finally:
                self.poll_in_progress.clear()
        finally:
            self.operation.release()
        return FEEDBACK_INTERVAL

    def _keep_agv_once(self) -> None:
        """Keep the AGV sample fresh only while someone listens to the event stream."""
        connection = self.agv_connection
        if not self.events.has_global_subscribers or connection.controller is None or not connection.session_connected:
            return
        try:
            DeviceService(self, "/api/agv/status")._get_agv_status(poll_revision=connection.id)
        except Exception:
            LOG.warning("AGV 状态后台刷新失败", exc_info=True)

    # ---- lifecycle
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.shutdown_event.set()
        try:
            if self.e350:
                self.e350.close()
            self._stop_robot_keepalive.set()
            if self._robot_keepalive_thread is not None:
                self._robot_keepalive_thread.join()
            if self.task_queue is not None:
                self.task_queue.close()
            if self.webhooks:
                self.webhooks.close()
            elif self.request_store:
                self.request_store.close()
            with self.operation:
                controller = self.connection.controller
                if controller is not None:
                    controller.disconnect()
            with self.agv_operation:
                agv = self.agv_connection.controller
                if agv is not None:
                    agv.disconnect()
        finally:
            if self.camera_hub is not None:
                self.camera_hub.close()

    def __enter__(self) -> "MDDriverRuntime":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class DeviceService(WorkflowExecution):
    """Robot, AGV and task-queue operations of one HTTP request.

    Handlers record their reply in `result` as (HTTP status, JSON object); a service is used for exactly one request.
    """

    server: MDDriverRuntime
    _report_task = False

    def __init__(self, server: MDDriverRuntime, path: str = ""):
        self.server = server
        self.path = path
        self.result: tuple[int, dict] | None = None

    def log_error(self, message: str, *args: object) -> None:
        LOG.error(message, *args)

    def _json(self, code: int, payload: dict) -> None:
        if self._report_task:
            report = TaskReport(self.path, payload["message"], code, payload.get("outcome"))
            self.server.task_report = report
            self._report_task = False
            LOG.info("任务结果 %s HTTP %d %s", report.path, code, report.message)
        self.result = (code, payload)

    def _error(self, code: int, message: str, *, outcome: str = "rejected") -> None:
        self._json(code, self.server.robot_error_payload(message, outcome=outcome))

    # ---- GET
    def not_found(self, message: str = "页面不存在") -> None:
        self._error(HTTPStatus.NOT_FOUND, message)

    def health(self) -> None:
        if self.server.workflow is None:
            self.not_found()
            return
        self._json(HTTPStatus.OK, {"ok": True, "mode": "managed", "programs": "/api/programs", "plates": "/api/plates"})

    def tasks_current(self) -> None:
        if self.server.workflow is None:
            self.not_found()
            return
        task = self.server.task_report
        self._json(HTTPStatus.OK, {"task": asdict(task) if task is not None else None})

    def tasks_list(self) -> None:
        if self.server.task_queue is None:
            self.not_found()
            return
        self._json(HTTPStatus.OK, self.server.task_queue.view())

    def tasks_item(self, task_id: str) -> None:
        if self.server.task_queue is None:
            self.not_found()
            return
        view = self.server.task_queue.task_view(task_id)
        if view is None:
            self._error(HTTPStatus.NOT_FOUND, "任务不存在或已超出保留范围")
        else:
            self._json(HTTPStatus.OK, view)

    def programs(self) -> None:
        catalog: dict[str, object] = {
            "programs": [{"program_id": key, **asdict(program)} for key, program in PROGRAMS.items()]
        }
        if self.server.workflow is not None:
            catalog["home"] = {"kind": "home", "name": "回 Home", "station": HOME_STATION}
        self._json(HTTPStatus.OK, catalog)

    def plates(self) -> None:
        self._json(HTTPStatus.OK, {"plates": [{"int2": key, "standard": plate.standard, **asdict(plate)} for key, plate in PLATES.items()]})

    def robot_config(self) -> None:
        self._json(HTTPStatus.OK, self.server.endpoint_config(self.server.connection))

    def robot_status(self, query: str) -> None:
        if query == "":
            self._get_status(include_plan_id=True)
        elif query == "include_plan_id=0":
            self._get_status(include_plan_id=False)
        else:
            parsed = parse_qs(query, keep_blank_values=True)
            revision = parsed.get("connection_id", [])
            if (
                set(parsed) != {"poll", "include_plan_id", "connection_id"}
                or parsed["poll"] != ["1"]
                or parsed["include_plan_id"] not in (["0"], ["1"])
                or len(revision) != 1
                or not revision[0].isascii()
                or not revision[0].isdecimal()
                or len(revision[0]) > 18
            ):
                self._error(HTTPStatus.BAD_REQUEST, "轮询参数无效")
                return
            self._get_status(include_plan_id=parsed["include_plan_id"] == ["1"], poll_revision=int(revision[0]))

    def agv_config(self) -> None:
        self._json(HTTPStatus.OK, self.server.endpoint_config(self.server.agv_connection))

    def agv_status(self, query: str) -> None:
        if query == "":
            self._get_agv_status()
            return
        parsed = parse_qs(query, keep_blank_values=True)
        revision = parsed.get("connection_id", [])
        if (
            set(parsed) != {"poll", "connection_id"}
            or parsed["poll"] != ["1"]
            or len(revision) != 1
            or not revision[0].isascii()
            or not revision[0].isdecimal()
            or len(revision[0]) > 18
        ):
            self._agv_error(HTTPStatus.BAD_REQUEST, "AGV 轮询参数无效")
            return
        self._get_agv_status(poll_revision=int(revision[0]))

    def preview_state(self) -> None:
        self._json(HTTPStatus.OK, self._preview_state())

    def _preview_state(self) -> dict:
        return {"ok": True, **self.server.preview_gate.state(self.server.camera_hub)}

    def _set_preview(self, payload: dict) -> None:
        enabled = payload.get("enabled")
        if payload.keys() != {"enabled"} or type(enabled) is not bool:
            self._error(HTTPStatus.BAD_REQUEST, '请传入 {"enabled": true 或 false}')
            return
        self.server.preview_gate.set_enabled(enabled)
        self._json(HTTPStatus.OK, self._preview_state())

    def _poll_reply(self, connection: Connection, status: dict | None = None) -> None:
        payload: dict[str, object] = {
            "ok": True,
            "connection_id": connection.id,
            "session_connected": connection.session_connected,
        }
        if status is None:
            payload["skipped"] = True
        else:
            payload.update(status=status, sampled_at=connection.feedback.sampled_at)
        self._json(HTTPStatus.OK, payload)

    def _get_status(self, *, include_plan_id: bool, poll_revision: int | None = None) -> None:
        polling = poll_revision is not None
        if (polling and self.server.command_pending.locked()) or not self.server.operation.acquire(blocking=False):
            if polling and self.server.connection.id != poll_revision:
                self._error(HTTPStatus.CONFLICT, "当前连接已变化，请重新加载页面")
            elif polling:
                self._poll_reply(self.server.connection)
            else:
                self._error(HTTPStatus.CONFLICT, "已有机器人操作进行中")
            return
        try:
            connection = self.server.connection
            if polling and connection.id != poll_revision:
                self._error(HTTPStatus.CONFLICT, "当前连接已变化，请重新加载页面")
                return
            controller = connection.controller
            if controller is None:
                self._error(HTTPStatus.CONFLICT, "请先连接机器人")
                return
            if not connection.session_connected and (polling or self.server.can_configure):
                self._error(HTTPStatus.CONFLICT, "Modbus TCP 会话已断开，请重新连接机器人")
                return
            sample = connection.feedback
            if polling:
                if monotonic() < sample.next_poll:
                    if sample.error is not None:
                        self._error(HTTPStatus.BAD_GATEWAY, sample.error)
                        return
                    self._poll_reply(connection, sample.for_request(include_plan_id))
                    return
                self.server.poll_in_progress.set()
            read_status = controller.read_status if connection.session_connected else controller.connect
            status = self._read_status(read_status, sample)
            if status is not None:
                sample.save(status)
                self._poll_reply(connection, sample.for_request(include_plan_id))
        finally:
            if polling:
                self.server.poll_in_progress.clear()
            self.server.operation.release()

    def _read_status(
        self, read_status: Callable[[], RobotStatus], feedback: FeedbackSample | None = None
    ) -> dict | None:
        try:
            return asdict(read_status())
        except ModbusError as exc:
            if feedback is not None:
                feedback.save(None, error=str(exc))
            self.log_error("Status read failed: %s", str(exc))
            self._error(HTTPStatus.BAD_GATEWAY, str(exc))
        except StartRejected as exc:
            self._error(HTTPStatus.CONFLICT, str(exc))
        return None

    # ---- POST
    def precheck_post(self) -> bool:
        """Path and mode rules that apply before the body is read. Records the error and returns False."""
        managed = self.server.workflow is not None
        if (
            self.path not in ROBOT_POST
            and self.path not in AGV_POST
            and self.path not in QUEUE_POST
            and self.path != PREVIEW_STATE
        ):
            self._error(HTTPStatus.NOT_FOUND, "接口不存在")
        elif managed and self.path in ("/api/start", "/api/write"):
            self._error(HTTPStatus.FORBIDDEN, "流程 API 请使用 /api/programs/start 执行程序")
        elif not managed and self.path in ("/api/programs/start", "/api/robot/control"):
            self._error(HTTPStatus.CONFLICT, "程序接口需要启用流程 API")
        else:
            return True
        return False

    def post(self, payload: dict) -> None:
        try:
            tool = self.server.e350
            starts = (
                self.path in DIRECT_TASKS
                or self.path in ("/api/tasks/resume", "/api/tasks/recover")
                or (self.path in ("/api/agv/control", "/api/robot/control") and payload.get("action") == "resume")
            )
            if tool and tool.controller and starts:
                if not tool.interlock.acquire(blocking=False):
                    self._error(HTTPStatus.CONFLICT, "设备操作正在进行")
                    return
                try:
                    if tool.motion_blocked():
                        self._error(HTTPStatus.CONFLICT, "E350 操作、握手未结束或停止未确认，请先核对电批状态")
                        return
                    self._post(payload)
                finally:
                    tool.interlock.release()
            else:
                self._post(payload)
        finally:  # push the new device state to event streams right away
            if self.path in ROBOT_POST:
                self.server.publish_robot()
            elif self.path in AGV_POST:
                self.server.publish_agv()

    def _post(self, payload: dict) -> None:
        managed = self.server.workflow is not None
        if self.path == PREVIEW_STATE:
            self._set_preview(payload)
            return
        if self.path in QUEUE_POST:
            self._handle_task_queue(payload)
            return

        if self.path.endswith("/connection") and type(payload.get("reconnect", False)) is not bool:
            self._error(HTTPStatus.BAD_REQUEST, "reconnect 必须是布尔值")
            return
        handle = self._handle_agv_post if self.path in AGV_POST else self._handle_robot_post
        if self.path == "/api/robot/control" and payload.get("action") == "resume":
            # AGV navigation and recovery use the same AGV-then-robot lock order.
            with self.server.agv_operation:
                handle(payload)
        elif (
            not managed
            or self.path == "/api/robot/control"
            or (self.path == "/api/agv/control" and payload.get("action") in AGV_NAVIGATION_CONTROLS)
        ):
            handle(payload)
        elif self.server.workflow_command.acquire(blocking=False):
            try:
                queue = self.server.task_queue
                if self.path in DIRECT_TASKS and queue is not None and queue.has_tasks:
                    self._error(HTTPStatus.CONFLICT, "任务队列已占用设备，请通过 /api/tasks 添加任务")
                elif self.path == "/api/programs/start":
                    self._report_task = True
                    self._task_progress("正在检查程序所需的设备状态")
                    self._start_program(self.server.connection, payload)
                elif self.path == "/api/agv/navigate":
                    self._report_task = True
                    self._task_progress("正在检查导航所需的设备状态")
                    self._navigate_managed(self.server.agv_connection, payload)
                elif self.path == "/api/agv/control" or self._connection_change_allowed():
                    handle(payload)
            finally:
                if self._report_task:
                    self.server.task_report = TaskReport(
                        self.path, "任务异常中止，执行结果未确认", HTTPStatus.INTERNAL_SERVER_ERROR, "unknown"
                    )
                    self._report_task = False
                self.server.workflow_command.release()
        else:
            task = self.server.task_report
            message = f"已有任务处理中。{task.message}" if task and task.http_status is None else "已有设备命令执行中"
            self._error(HTTPStatus.CONFLICT, message)

    def _connection_change_allowed(self) -> bool:
        # The workflow lock serializes requests with the worker. Direct starts
        # release it before motion ends, so also check the devices themselves.
        server = self.server
        workflow = server.workflow
        error = self._agv_error if self.path in AGV_POST else self._error
        if workflow is None:
            error(HTTPStatus.CONFLICT, "工作流未就绪")
            return False
        if server.task_queue is not None and server.task_queue.has_active:
            error(HTTPStatus.CONFLICT, "任务执行中，连接配置已锁定")
            return False
        try:
            if server.connection.session_connected:
                with server.operation:
                    controller = server.connection.controller
                    if controller is None:
                        raise StartRejected("请先连接机械臂")
                    robot = controller.read_status()
                if robot.running or robot.paused:
                    raise StartRejected("机械臂程序运行或暂停中，连接配置已锁定")
            if server.agv_connection.session_connected:
                vehicle = self._workflow_agv_status()
                workflow.observe_vehicle(vehicle)
                if not vehicle.speed["is_stop"] or vehicle.navigation["task_status"] not in (0, 4, 5, 6):
                    raise AgvRejected("AGV 正在移动或导航，连接配置已锁定")
            if workflow.navigation is not None:
                raise AgvRejected("导航尚未结束，请先核对并恢复任务")
        except (StartRejected, AgvRejected, ModbusError, AgvError) as exc:
            error(HTTPStatus.CONFLICT, str(exc))
            return False
        return True

    def _save_endpoint(self, connection: Connection | AgvConnection, payload: dict) -> None:
        robot = isinstance(connection, Connection)
        path = self.server.robot_path if robot else self.server.agv_path
        error = self._error if robot else self._agv_error
        if set(payload) != {"connection_id"}:
            error(HTTPStatus.BAD_REQUEST, "仅允许保存当前已验证的连接，请只传 connection_id")
            return
        if path is None or not connection.session_connected or connection.controller is None:
            error(HTTPStatus.CONFLICT, "请先连接设备，并确认服务已指定对应的启动配置文件")
            return
        try:
            save_endpoint(path, connection.controller.config)
        except (ValueError, OSError):
            error(HTTPStatus.CONFLICT, "未能保存配置，请检查启动文件格式及写入权限")
            return
        self._json(HTTPStatus.OK, {"ok": True, "connection_id": connection.id})

    def _handle_task_queue(self, payload: dict) -> None:
        queue = self.server.task_queue
        if queue is None:
            self._error(HTTPStatus.NOT_FOUND, "流程 API 未启用任务队列")
            return
        try:
            if self.path in TASK_SUBMISSIONS:
                if self.path == "/api/tasks/program-15":
                    if payload.keys() - {"confirmed", "request_id", "callback_url", "force_calibration"}:
                        raise ValueError("程序 15 专用接口仅接受 confirmed、request_id、callback_url 和 force_calibration")
                    payload = {**payload, "kind": "program", "program_id": 15}
                task = queue.submit(payload)
                self._json(
                    HTTPStatus.ACCEPTED,
                    {
                        "task": task.view(),
                        "status_url": f"/api/tasks/{task.id}",
                        "message": "任务已登记",
                        **task.delivery_info(),
                    },
                )
                return
            if self.path == "/api/tasks/reorder":
                queue.reorder(payload.get("task_ids"), payload.get("expected_order"))
            elif self.path == "/api/tasks/cancel":
                queue.cancel(payload.get("task_id"))
            elif self.path == "/api/tasks/pause":
                queue.pause()
            elif self.path == "/api/tasks/recover":
                self._recover_tasks(queue, payload)
                return
            else:
                queue.resume()
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except QueueConflict as exc:
            self._error(HTTPStatus.CONFLICT, str(exc))
            return
        self._json(HTTPStatus.OK, queue.view())

    def _recover_tasks(self, queue: TaskQueue, payload: dict) -> None:
        expected_order = payload.get("expected_order")
        if payload.get("confirmed") is not True:
            raise ValueError("请先现场核对设备、控制输入和盘的位置，并传入 confirmed: true")
        if not isinstance(expected_order, list) or not all(isinstance(item, str) for item in expected_order):
            raise ValueError("expected_order 必须是刷新时的等待任务 ID 列表")

        server = self.server
        workflow = server.workflow
        assert workflow is not None
        if not server.workflow_command.acquire(blocking=False):
            raise QueueConflict("已有设备命令执行中，请等待结束")
        try:
            robot, agv = server.connection, server.agv_connection
            if self._stale_connection(robot.id, payload) or self._stale_connection(
                agv.id, payload, "agv_connection_id"
            ):
                raise QueueConflict("设备连接已变化，请刷新后重新确认")
            arm, vehicle = robot.controller, agv.controller
            if arm is None or vehicle is None or not agv.session_connected:
                raise QueueConflict("请先配置机械臂并连接 AGV")
            with server.agv_operation, server.operation:
                vehicle_status = self._read_agv_status(vehicle.read_status, agv.feedback)
                if vehicle_status is None:
                    return
                agv.feedback.save(vehicle_status)
                workflow.require_vehicle_ready(AgvStatus(**vehicle_status), recovering=True)
                arm_status = self._read_status(
                    arm.read_status if robot.session_connected else arm.connect, robot.feedback
                )
                if arm_status is None:
                    return
                robot.feedback.save(arm_status)
                workflow.require_robot_stopped(RobotStatus(**arm_status))
                count = queue.recover(expected_order)
                arm.blocked_reason = None
                server.startup_failure = None
                workflow.record_recovery()
                server.task_report = None
        except (StartRejected, AgvRejected) as exc:
            raise QueueConflict(str(exc)) from exc
        finally:
            server.workflow_command.release()
        self._json(HTTPStatus.OK, {**queue.view(), "message": f"已取消 {count} 条等待任务并恢复控制"})

    def _task_progress(self, message: str) -> None:
        self.server.task_report = TaskReport(self.path, message)

    def _handle_robot_post(self, payload: dict) -> None:
        if not self.server.command_pending.acquire(blocking=False):
            self._error(HTTPStatus.CONFLICT, "已有机器人操作进行中")
            return
        acquired = self.server.operation.acquire(blocking=False)
        try:
            if not acquired and self.server.poll_in_progress.is_set():
                # At most one interactive action waits for an in-flight status read.
                controller = self.server.connection.controller
                timeout = controller.config.io_timeout if controller is not None else 1.0
                acquired = self.server.operation.acquire(timeout=2 * timeout + 0.5)
            if not acquired:
                self._error(HTTPStatus.CONFLICT, "已有机器人操作进行中")
                return
            connection = self.server.connection
            revision = payload.get("connection_id")
            if (self.server.can_configure or revision is not None or self.path == "/api/robot/control") and (
                type(revision) is not int or revision != connection.id
            ):
                self._error(HTTPStatus.CONFLICT, "当前连接已变化，请刷新页面后再操作")
            elif self.path == "/api/start":
                self._start(connection, payload)
            elif self.path == "/api/write":
                self._write(connection, payload)
            elif self.path == "/api/robot/control":
                self._robot_control(connection, payload)
            elif self.path == "/api/settings":
                self._update_settings(connection, payload)
            elif self.path == "/api/connection/save":
                self._save_endpoint(connection, payload)
            elif self.path == "/api/disconnect":
                self._disconnect(connection)
            else:
                self._switch_connection(connection, payload)
        finally:
            if acquired:
                self.server.operation.release()
            self.server.command_pending.release()

    def _robot_control(self, connection: Connection, payload: dict) -> None:
        action = payload.get("action")
        fields = {"action", "connection_id", "confirmed"}
        if action == "set_speed":
            fields.add("speed")
        speed = payload.get("speed")
        if action not in ("pause", "resume", "stop", "clear_errors", "set_speed"):
            self._error(HTTPStatus.BAD_REQUEST, "机器人操作须为 pause、resume、stop、clear_errors 或 set_speed")
            return
        if payload.get("confirmed") is not True or payload.keys() - fields:
            self._error(HTTPStatus.BAD_REQUEST, "请传入 confirmed: true 和该操作支持的参数")
            return
        if action == "set_speed" and (type(speed) is not int or not 1 <= speed <= 100):
            self._error(HTTPStatus.BAD_REQUEST, "speed 须为 1–100 的整数百分比")
            return
        arm = connection.controller
        if arm is None or not connection.session_connected or not connection.allow_start:
            self._error(HTTPStatus.CONFLICT, "请先连接机械臂并启用控制")
            return
        queue = self.server.task_queue
        assert queue is not None
        try:
            resume_program = None
            if action == "resume":
                workflow = self.server.workflow
                agv = self.server.agv_connection
                assert workflow is not None
                if agv.controller is None or not agv.session_connected:
                    raise AgvRejected("继续程序前请先连接 AGV 并确认其停稳")
                resume_program = workflow.program_for_resume(agv.controller.read_status(), self._workflow_connection())
            outcome, status = arm.control(action, speed, resume_program=resume_program)
        except (StartRejected, AgvRejected) as exc:
            self._error(HTTPStatus.CONFLICT, str(exc))
            return
        except AgvError as exc:
            self.server.agv_connection.feedback.save(None, error=str(exc))
            self._error(HTTPStatus.BAD_GATEWAY, f"无法确认 AGV 状态。{exc}")
            return
        except (RobotControlUnknown, ModbusError) as exc:
            connection.feedback.save(None, error=str(exc))
            if isinstance(exc, RobotControlUnknown):
                queue.pause()
                self._error(HTTPStatus.BAD_GATEWAY, str(exc), outcome="unknown")
            else:
                self._error(HTTPStatus.BAD_GATEWAY, str(exc))
            return
        if action == "stop":
            queue.pause()
            workflow = self.server.workflow
            assert workflow is not None
            workflow.invalidate_completion()
        sample = asdict(status)
        if action != "set_speed":
            connection.feedback.save(sample)
        result: dict[str, object] = {"ok": True, "action": action, "outcome": outcome, "status": sample}
        if action == "set_speed":
            result["speed"] = speed
        self._json(HTTPStatus.OK, result)

    def _switch_connection(self, previous: Connection, payload: dict) -> None:
        if not self.server.can_configure:
            self._error(HTTPStatus.CONFLICT, "当前连接由启动配置文件指定")
            return
        if previous.reconfiguration_locked:
            self._error(HTTPStatus.CONFLICT, previous.blocked_reason or "当前配置已锁定")
            return

        controller = previous.controller
        try:
            config = parse_robot_connection(payload, controller.config if controller is not None else None)
            include_plan_id = payload.get("include_plan_id", True)
            if type(include_plan_id) is not bool:
                raise ValueError("include_plan_id 必须为布尔值")
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return

        same_endpoint = controller is not None and (controller.config.host, controller.config.port) == (
            config.host,
            config.port,
        )
        if self.server.workflow is not None and not same_endpoint:
            config = replace(config, exclusive_control_word=False)
        if controller is not None and same_endpoint:
            candidate = controller
            if payload.get("reconnect") is True:
                candidate.disconnect()
            status = self._read_status(lambda: candidate.connect(config), previous.feedback)
        else:
            candidate = RobotController(config)
            status = self._read_status(candidate.connect)
        if status is None:
            if candidate is not controller:
                candidate.disconnect()
            return

        if controller is not None and not same_endpoint:
            controller.disconnect()
        connection = Connection(previous.id + 1, candidate, True)
        connection.feedback.save(status)
        self.server.connection = connection
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": self.server.endpoint_config(connection),
                "status": connection.feedback.for_request(include_plan_id),
                "sampled_at": connection.feedback.sampled_at,
            },
        )

    def _update_settings(self, previous: Connection, payload: dict) -> None:
        if not self.server.can_configure:
            self._error(HTTPStatus.CONFLICT, "当前连接由启动配置文件指定")
            return
        if previous.reconfiguration_locked:
            self._error(HTTPStatus.CONFLICT, previous.blocked_reason or "当前配置已锁定")
            return
        controller = previous.controller
        if controller is None:
            self._error(HTTPStatus.CONFLICT, "请先连接机器人")
            return
        try:
            config = parse_robot_settings(payload, controller.config)
            include_plan_id = payload.get("include_plan_id", True)
            if type(include_plan_id) is not bool:
                raise ValueError("include_plan_id 必须为布尔值")
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return

        status: dict | None = None
        if previous.session_connected:

            def _apply_settings() -> RobotStatus:
                updated = controller.update_settings(config)
                assert updated is not None
                return updated

            status = self._read_status(_apply_settings, previous.feedback)
            if status is None:
                return
        else:
            try:
                controller.update_settings(config)
            except StartRejected as exc:
                self._error(HTTPStatus.CONFLICT, str(exc))
                return

        connection = Connection(previous.id + 1, controller, previous.allow_start)
        if status is not None:
            connection.feedback.save(status)
        self.server.connection = connection
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": self.server.endpoint_config(connection),
                "status": (connection.feedback.for_request(include_plan_id) if status is not None else None),
                "sampled_at": connection.feedback.sampled_at,
            },
        )

    def _disconnect(self, connection: Connection) -> None:
        if connection.controller is not None:
            connection.controller.disconnect()
        connection = Connection(connection.id + 1, connection.controller, connection.allow_start)
        self.server.connection = connection
        self._json(
            HTTPStatus.OK,
            {"ok": True, "config": self.server.endpoint_config(connection), "status": None},
        )

    def _start(self, connection: Connection, payload: dict) -> None:
        controller = connection.controller
        blocked_reason = connection.blocked_reason
        if blocked_reason is not None or controller is None:
            self._error(HTTPStatus.CONFLICT, blocked_reason or "请先连接机器人")
            return
        if not connection.session_connected:
            self._error(HTTPStatus.CONFLICT, "Modbus TCP 会话已断开，请先建立连接")
            return
        if payload.get("confirmed") is not True:
            self._error(HTTPStatus.BAD_REQUEST, "请在页面上确认启动")
            return
        if "routes" in payload:
            try:
                routes = parse_route_items(payload["routes"])
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, str(exc))
                return
            connection.feedback.save(None)
            result = controller.start(routes=routes)
        else:
            if not is_route_value(payload.get("route_value")):
                self._error(HTTPStatus.BAD_REQUEST, "路由值必须是有符号 32 位整数")
                return
            connection.feedback.save(None)
            result = controller.start(payload["route_value"])
        self._start_response(connection, result)

    def _start_program(self, connection: Connection, payload: dict) -> None:
        if self._stale_connection(connection.id, payload):
            self._error(HTTPStatus.CONFLICT, "当前机械臂连接已变化，请重新读取配置")
            return
        try:
            if payload.get("confirmed") is not True:
                raise ValueError("请求必须包含 confirmed: true")
            if payload.keys() - {"program_id", "int2", "int3", "force_calibration", "confirmed", "connection_id"}:
                raise ValueError("程序启动仅接受 program_id、int2、int3、force_calibration、confirmed 和 connection_id")
            calibrate = payload.get("force_calibration", False)
            if type(calibrate) is not bool:
                raise ValueError("force_calibration 必须是布尔值")
            result = self._execute_program(
                payload.get("program_id"), payload.get("int2"), payload.get("int3"), force_calibration=calibrate
            )
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except (AgvRejected, StartRejected) as exc:
            self._error(HTTPStatus.CONFLICT, str(exc))
            return
        except TimeoutError as exc:
            self._error(HTTPStatus.GATEWAY_TIMEOUT, str(exc))
            return
        except (AgvDispatchUnknown, WorkflowUnknown) as exc:
            self._error(HTTPStatus.BAD_GATEWAY, str(exc), outcome="unknown")
            return
        except (AgvError, ModbusError) as exc:
            self._error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        self._start_response(connection, result)

    def _stale_connection(self, current: int, data: dict, field: str = "connection_id") -> bool:
        revision = data.get(field)
        return type(revision) is not int or revision != current

    def _start_response(self, connection: Connection, result: dict) -> None:
        result["connection_id"] = connection.id
        result["session_connected"] = connection.session_connected
        code = {"started": HTTPStatus.OK, "rejected": HTTPStatus.CONFLICT, "unknown": HTTPStatus.BAD_GATEWAY}[
            result["outcome"]
        ]
        self._json(code, result)

    def _write(self, connection: Connection, payload: dict) -> None:
        controller = connection.controller
        if controller is None:
            self._error(HTTPStatus.CONFLICT, "请先连接机器人")
            return
        if not connection.allow_start:
            self._error(HTTPStatus.CONFLICT, "当前为真机只读模式，禁止写入")
            return
        if controller.blocked_reason is not None:
            self._error(HTTPStatus.CONFLICT, controller.blocked_reason)
            return
        if not connection.session_connected:
            self._error(HTTPStatus.CONFLICT, "Modbus TCP 会话已断开，请先建立连接")
            return
        try:
            item = parse_write_item(payload)
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        try:
            result = controller.write_value(item)
        except StartRejected as exc:
            self._error(HTTPStatus.CONFLICT, str(exc))
            return
        except ModbusError as exc:
            connection.feedback.save(None, error=str(exc))
            self._error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        if result.get("status") is not None:
            connection.feedback.save(result["status"])
            result["sampled_at"] = connection.feedback.sampled_at
        result["connection_id"] = connection.id
        result["session_connected"] = connection.session_connected
        self._json(HTTPStatus.OK, result)

    def _agv_error(self, code: int, message: str, *, outcome: str = "rejected") -> None:
        connection = self.server.agv_connection
        self._json(
            code,
            {
                "ok": False,
                "message": message,
                "outcome": outcome,
                "connection_id": connection.id,
                "session_connected": connection.session_connected,
            },
        )

    def _agv_poll_reply(self, connection: AgvConnection, status: dict | None = None) -> None:
        payload: dict[str, object] = {
            "ok": True,
            "connection_id": connection.id,
            "session_connected": connection.session_connected,
        }
        if status is None:
            payload["skipped"] = True
        else:
            payload.update(status=status, sampled_at=connection.feedback.sampled_at)
        self._json(HTTPStatus.OK, payload)

    def _read_agv_status(self, reader: Callable[[], AgvStatus], feedback: FeedbackSample | None = None) -> dict | None:
        try:
            return asdict(reader())
        except AgvError as exc:
            if feedback is not None:
                feedback.save(None, error=str(exc))
            self.log_error("AGV status read failed: %s", str(exc))
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc))
        except AgvRejected as exc:
            self._agv_error(HTTPStatus.CONFLICT, str(exc))
        return None

    def _get_agv_status(self, *, poll_revision: int | None = None) -> None:
        polling = poll_revision is not None
        if (polling and self.server.agv_command_pending.locked()) or not self.server.agv_operation.acquire(
            blocking=False
        ):
            if polling and self.server.agv_connection.id != poll_revision:
                self._agv_error(HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请重新加载页面")
            elif polling:
                self._agv_poll_reply(self.server.agv_connection)
            else:
                self._agv_error(HTTPStatus.CONFLICT, "已有 AGV 操作进行中")
            return
        try:
            connection = self.server.agv_connection
            if polling and connection.id != poll_revision:
                self._agv_error(HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请重新加载页面")
                return
            controller = connection.controller
            if controller is None:
                self._agv_error(HTTPStatus.CONFLICT, "请先连接 AGV")
                return
            if not connection.session_connected and (polling or self.server.can_configure_agv):
                self._agv_error(HTTPStatus.CONFLICT, "AGV 会话已断开，请重新连接")
                return
            sample = connection.feedback
            if polling:
                if monotonic() < sample.next_poll:
                    if sample.error is not None:
                        self._agv_error(HTTPStatus.BAD_GATEWAY, sample.error)
                        return
                    self._agv_poll_reply(connection, sample.status)
                    return
                self.server.agv_poll_in_progress.set()
            reader = controller.read_status if connection.session_connected else controller.connect
            status = self._read_agv_status(reader, sample)
            if status is not None:
                workflow = self.server.workflow
                if workflow is not None and self.server.workflow_command.acquire(blocking=False):
                    try:
                        workflow.observe_vehicle(AgvStatus(**status))
                    finally:
                        self.server.workflow_command.release()
                sample.save(status)
                self._agv_poll_reply(connection, status)
        finally:
            if polling:
                self.server.agv_poll_in_progress.clear()
            self.server.agv_operation.release()

    def _handle_agv_post(self, payload: dict) -> None:
        if not self.server.agv_command_pending.acquire(blocking=False):
            self._agv_error(HTTPStatus.CONFLICT, "已有 AGV 操作进行中")
            return
        acquired = self.server.agv_operation.acquire(blocking=False)
        try:
            navigation_control = (
                self.server.workflow is not None
                and self.path == "/api/agv/control"
                and payload.get("action") in AGV_NAVIGATION_CONTROLS
            )
            if not acquired and (navigation_control or self.server.agv_poll_in_progress.is_set()):
                controller = self.server.agv_connection.controller
                timeout = (controller.config.recv_timeout_ms / 1000.0) if controller is not None else 3.0
                acquired = self.server.agv_operation.acquire(timeout=min(2 * timeout + 0.5, 10.0))
            if not acquired:
                self._agv_error(HTTPStatus.CONFLICT, "已有 AGV 操作进行中")
                return
            connection = self.server.agv_connection
            revision = payload.get("connection_id")
            if (self.server.can_configure_agv or revision is not None) and (
                type(revision) is not int or revision != connection.id
            ):
                self._agv_error(HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请刷新页面后再操作")
            elif self.path == "/api/agv/connection":
                self._agv_switch_connection(connection, payload)
            elif self.path == "/api/agv/settings":
                self._agv_update_settings(connection, payload)
            elif self.path == "/api/agv/connection/save":
                self._save_endpoint(connection, payload)
            elif self.path == "/api/agv/disconnect":
                self._agv_disconnect(connection)
            elif self.path == "/api/agv/navigate":
                self._agv_navigate(connection, payload)
            else:
                self._agv_control(connection, payload)
        finally:
            if acquired:
                self.server.agv_operation.release()
            self.server.agv_command_pending.release()

    def _agv_switch_connection(self, previous: AgvConnection, payload: dict) -> None:
        if not self.server.can_configure_agv:
            self._agv_error(HTTPStatus.CONFLICT, "当前 AGV 连接由启动配置文件指定")
            return
        controller = previous.controller
        try:
            config = parse_agv_connection(payload, controller.config if controller is not None else None)
        except ValueError as exc:
            self._agv_error(HTTPStatus.BAD_REQUEST, str(exc))
            return

        same_transport = controller is not None and (
            controller.config.host,
            controller.config.status_port,
            controller.config.control_port,
            controller.config.navigation_port,
            controller.config.config_port,
            controller.config.operation_port,
            controller.config.connect_timeout_ms,
            controller.config.send_timeout_ms,
            controller.config.recv_timeout_ms,
        ) == (
            config.host,
            config.status_port,
            config.control_port,
            config.navigation_port,
            config.config_port,
            config.operation_port,
            config.connect_timeout_ms,
            config.send_timeout_ms,
            config.recv_timeout_ms,
        )
        workflow = self.server.workflow
        if workflow is not None and workflow.navigation is not None and not same_transport:
            self._agv_error(HTTPStatus.CONFLICT, "请先结束当前导航，再切换 AGV")
            return
        if controller is not None and same_transport:
            candidate = controller
            if payload.get("reconnect") is True:
                candidate.disconnect()
            status = self._read_agv_status(lambda: candidate.connect(config), previous.feedback)
        else:
            candidate = AgvController(config)
            status = self._read_agv_status(candidate.connect)
        if status is None:
            if candidate is not controller:
                candidate.disconnect()
            return

        if controller is not None and candidate is not controller:
            controller.disconnect()
        connection = AgvConnection(previous.id + 1, candidate)
        connection.feedback.save(status)
        self.server.agv_connection = connection
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": self.server.endpoint_config(connection),
                "status": status,
                "sampled_at": connection.feedback.sampled_at,
            },
        )

    def _agv_update_settings(self, previous: AgvConnection, payload: dict) -> None:
        if not self.server.can_configure_agv:
            self._agv_error(HTTPStatus.CONFLICT, "当前 AGV 连接由启动配置文件指定")
            return
        controller = previous.controller
        if controller is None:
            self._agv_error(HTTPStatus.CONFLICT, "请先连接 AGV")
            return
        try:
            config = parse_agv_settings(payload, controller.config)
            controller.update_settings(config)
        except ValueError as exc:
            self._agv_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except AgvRejected as exc:
            self._agv_error(HTTPStatus.CONFLICT, str(exc))
            return

        connection = AgvConnection(previous.id + 1, controller, previous.feedback)
        self.server.agv_connection = connection
        self._json(HTTPStatus.OK, {"ok": True, "config": self.server.endpoint_config(connection)})

    def _agv_disconnect(self, connection: AgvConnection) -> None:
        if connection.controller is not None:
            connection.controller.disconnect()
        next_connection = AgvConnection(connection.id + 1, connection.controller)
        self.server.agv_connection = next_connection
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": self.server.endpoint_config(next_connection),
                "status": None,
            },
        )

    def _agv_navigate(self, connection: AgvConnection, payload: dict) -> None:
        controller = connection.controller
        if controller is None:
            self._agv_error(HTTPStatus.CONFLICT, "请先连接 AGV")
            return
        if not connection.session_connected:
            self._agv_error(HTTPStatus.CONFLICT, "AGV 会话已断开，请先建立连接")
            return
        if payload.get("confirmed") is not True:
            self._agv_error(HTTPStatus.BAD_REQUEST, "请在页面上确认发送站点导航指令")
            return
        try:
            result = controller.navigate(
                payload.get("target_ids"),
                source_id=payload.get("source_id"),
                max_speed=payload.get("max_speed"),
                angle=payload.get("angle"),
                method=payload.get("method"),
            )
        except ValueError as exc:
            self._agv_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except AgvRejected as exc:
            self._agv_error(HTTPStatus.CONFLICT, str(exc))
            return
        except AgvDispatchUnknown as exc:
            connection.feedback.save(None, error=str(exc))
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc), outcome="unknown")
            return
        except AgvError as exc:
            connection.feedback.save(None, error=str(exc))
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        self._agv_command_reply(connection, result)

    def _navigate_managed(self, connection: AgvConnection, payload: dict) -> None:
        if self._stale_connection(connection.id, payload):
            self._agv_error(HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请重新读取配置")
            return
        try:
            if payload.get("confirmed") is not True:
                raise ValueError("请求必须包含 confirmed: true")
            targets = parse_target_stations(payload.get("target_ids"))
            validate_navigation_options(payload.get("max_speed"), payload.get("angle"), payload.get("method"))
            result, _ = self._execute_navigation(targets, payload)
        except ValueError as exc:
            self._agv_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except (AgvRejected, StartRejected) as exc:
            self._agv_error(HTTPStatus.CONFLICT, str(exc))
            return
        except TimeoutError as exc:
            self._agv_error(HTTPStatus.GATEWAY_TIMEOUT, str(exc))
            return
        except (AgvDispatchUnknown, WorkflowUnknown) as exc:
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc), outcome="unknown")
            return
        except (AgvError, ModbusError) as exc:
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return
        self._agv_command_reply(connection, result)

    def _agv_command_reply(self, connection: AgvConnection, result: dict) -> None:
        if result.get("status") is not None:
            connection.feedback.save(result["status"])
            result["sampled_at"] = connection.feedback.sampled_at
        result["connection_id"] = connection.id
        result["session_connected"] = connection.session_connected
        self._json(HTTPStatus.OK, result)

    def _agv_control(self, connection: AgvConnection, payload: dict) -> None:
        controller = connection.controller
        if controller is None:
            self._agv_error(HTTPStatus.CONFLICT, "请先连接 AGV")
            return
        if not connection.session_connected:
            self._agv_error(HTTPStatus.CONFLICT, "AGV 会话已断开，请先建立连接")
            return
        workflow = self.server.workflow
        action = payload.get("action")
        try:
            if workflow is not None and action == "resume":
                workflow.prepare_resume(
                    self._workflow_robot_status(), controller.read_status(), self._workflow_connection()
                )
            result = controller.control_navigation(action)
        except ValueError as exc:
            self._agv_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except (AgvRejected, StartRejected) as exc:
            self._agv_error(HTTPStatus.CONFLICT, str(exc))
            return
        except (AgvError, ModbusError) as exc:
            connection.feedback.save(None, error=str(exc))
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        if workflow is not None and action == "cancel":
            workflow.record_cancel()
        self._agv_command_reply(connection, result)


class WebServer(MDDriverRuntime):
    """The runtime bound to a TCP port and served by Uvicorn (embedding and tests; the CLI runs Uvicorn itself)."""

    def __init__(self, port: int, controller: RobotController | None = None, **options):
        super().__init__(controller, **options)
        self._socket: socket.socket | None = None
        try:
            import uvicorn

            from .api_fastapi import create_fastapi_app

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._socket = sock
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((self.listen, port))
            sock.listen(128)
            self.server_address = sock.getsockname()
            self.server_port: int = self.server_address[1]
            self.app = create_fastapi_app(self)
            config = uvicorn.Config(
                self.app,
                host=self.listen,
                port=self.server_port,
                proxy_headers=False,
                log_level="error",
                timeout_graceful_shutdown=5,
            )
            self._uvicorn = uvicorn.Server(config)
        except BaseException:
            self.server_close()
            raise

    def serve_forever(self, poll_interval: float = 0.2) -> None:
        assert self._socket is not None
        self._uvicorn.run(sockets=[self._socket])

    def shutdown(self) -> None:
        self.shutdown_event.set()
        uvicorn_server = getattr(self, "_uvicorn", None)
        if uvicorn_server is not None:
            uvicorn_server.should_exit = True

    def server_close(self) -> None:
        self.shutdown()
        if self._socket is not None:
            with suppress(OSError):
                self._socket.close()
        self.close()

    def __enter__(self) -> "WebServer":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.server_close()
