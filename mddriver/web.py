import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import randbits
from threading import Event, Lock
from time import monotonic, time
from urllib.parse import parse_qs, urlsplit

from .agv import (
    AgvConfig,
    AgvController,
    AgvError,
    AgvRejected,
    parse_agv_connection,
    parse_agv_settings,
    sdk_available,
)
from .config import (
    OUTPUT_INT_BASE,
    STATUS_REGISTER_COUNT,
    RobotConfig,
    is_route_value,
    parse_robot_connection,
    parse_robot_settings,
)
from .modbus import ModbusError
from .robot import RobotController, RobotStatus, StartRejected

STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}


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
        self.next_poll = monotonic() + 1.0

    def for_request(self, include_plan_id: bool) -> dict | None:
        if self.status is None or self.status["plan_id"] is None:
            return None if include_plan_id else self.status
        if include_plan_id:
            return self.status
        registers = {
            k: v for k, v in self.status["registers"].items() if k < OUTPUT_INT_BASE
        }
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
        return self.controller is not None and (
            not self.allow_start or self.controller.blocked_reason is not None
        )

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
        connected = self.controller is not None
        config = self.controller.config if connected else RobotConfig()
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
        if not sdk_available() and (
            self.controller is None or self.controller._client_factory is None
        ):
            return "未安装 flexiv_amr SDK（请使用 Python 3.12 并安装对应平台 wheel）"
        if self.controller is None:
            return "请先填写 AGV IP 并连接"
        return None

    def settings(self, *, can_configure: bool) -> dict:
        connected = self.controller is not None
        config = self.controller.config if connected else AgvConfig()
        blocked_reason = self.blocked_reason
        return {
            "connection_id": self.id,
            "sdk_available": sdk_available()
            or (
                self.controller is not None
                and self.controller._client_factory is not None
            ),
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


class WebServer(ThreadingHTTPServer):
    def __init__(
        self,
        port: int,
        controller: RobotController | None = None,
        *,
        allow_start: bool = False,
        can_configure: bool = True,
        agv_controller: AgvController | None = None,
        can_configure_agv: bool = True,
    ):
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
        super().__init__(("127.0.0.1", port), RequestHandler)

    def server_close(self) -> None:
        try:
            with self.operation:
                controller = self.connection.controller
                if controller is not None:
                    controller.disconnect()
            with self.agv_operation:
                agv = self.agv_connection.controller
                if agv is not None:
                    agv.disconnect()
        finally:
            super().server_close()


class RequestHandler(BaseHTTPRequestHandler):
    server: WebServer

    def setup(self) -> None:
        self.request.settimeout(5)
        super().setup()

    def _response(self, code: int, content: bytes, media_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", media_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(content)

    def _json(self, code: int, payload: dict) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._response(code, content, "application/json; charset=utf-8")

    def _error(self, code: int, message: str) -> None:
        connection = self.server.connection
        self._json(
            code,
            {
                "ok": False,
                "message": message,
                "outcome": "rejected",
                "steps": [],
                "connection_id": connection.id,
                "session_connected": connection.session_connected,
            },
        )

    def _allowed_host(self) -> str | None:
        port = self.server.server_port
        hosts = self.headers.get_all("Host", [])
        suffix = "" if port == 80 else f":{port}"
        if len(hosts) == 1 and hosts[0] in (f"127.0.0.1{suffix}", f"localhost{suffix}"):
            return hosts[0]
        return None

    def do_GET(self) -> None:
        if self._allowed_host() is None:
            self._error(HTTPStatus.FORBIDDEN, "请使用服务显示的本机地址")
            return
        if self.path in ASSETS:
            filename, media_type = ASSETS[self.path]
            self._response(HTTPStatus.OK, (STATIC / filename).read_bytes(), media_type)
        elif self.path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
        elif self.path == "/api/config":
            self._json(
                HTTPStatus.OK,
                self.server.connection.settings(
                    can_configure=self.server.can_configure
                ),
            )
        elif self.path in ("/api/status", "/api/status?include_plan_id=0"):
            self._get_status(include_plan_id=self.path == "/api/status")
        elif urlsplit(self.path).path == "/api/status":
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            revision = query.get("connection_id", [])
            if (
                set(query) != {"poll", "include_plan_id", "connection_id"}
                or query["poll"] != ["1"]
                or query["include_plan_id"] not in (["0"], ["1"])
                or len(revision) != 1
                or not revision[0].isascii()
                or not revision[0].isdecimal()
                or len(revision[0]) > 18
            ):
                self._error(HTTPStatus.BAD_REQUEST, "轮询参数无效")
                return
            self._get_status(
                include_plan_id=query["include_plan_id"] == ["1"],
                poll_revision=int(revision[0]),
            )
        elif self.path == "/api/agv/config":
            self._json(
                HTTPStatus.OK,
                self.server.agv_connection.settings(
                    can_configure=self.server.can_configure_agv
                ),
            )
        elif self.path == "/api/agv/status":
            self._get_agv_status()
        elif urlsplit(self.path).path == "/api/agv/status":
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            revision = query.get("connection_id", [])
            if (
                set(query) != {"poll", "connection_id"}
                or query["poll"] != ["1"]
                or len(revision) != 1
                or not revision[0].isascii()
                or not revision[0].isdecimal()
                or len(revision[0]) > 18
            ):
                self._agv_error(HTTPStatus.BAD_REQUEST, "AGV 轮询参数无效")
                return
            self._get_agv_status(poll_revision=int(revision[0]))
        else:
            self._error(HTTPStatus.NOT_FOUND, "页面不存在")

    def _poll_reply(self, connection: Connection, status: dict | None = None) -> None:
        payload = {
            "ok": True,
            "connection_id": connection.id,
            "session_connected": connection.session_connected,
        }
        if status is None:
            payload["skipped"] = True
        else:
            payload.update(status=status, sampled_at=connection.feedback.sampled_at)
        self._json(HTTPStatus.OK, payload)

    def _get_status(
        self, *, include_plan_id: bool, poll_revision: int | None = None
    ) -> None:
        polling = poll_revision is not None
        if (
            polling and self.server.command_pending.locked()
        ) or not self.server.operation.acquire(blocking=False):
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
            if not connection.session_connected and (
                polling or self.server.can_configure
            ):
                self._error(
                    HTTPStatus.CONFLICT, "Modbus TCP 会话已断开，请重新连接机器人"
                )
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
            read_status = (
                controller.read_status
                if connection.session_connected
                else controller.connect
            )
            status = self._read_status(read_status, sample)
            if status is not None:
                sample.save(status)
                self._poll_reply(connection, sample.for_request(include_plan_id))
        finally:
            if polling:
                self.server.poll_in_progress.clear()
            self.server.operation.release()

    def _read_status(
        self,
        read_status: Callable[[], RobotStatus],
        feedback: FeedbackSample | None = None,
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

    def do_POST(self) -> None:
        host = self._allowed_host()
        if host is None or self.headers.get_all("Origin", []) != [f"http://{host}"]:
            self._error(HTTPStatus.FORBIDDEN, "操作请求必须来自本机控制页面")
            return
        robot_paths = ("/api/start", "/api/connection", "/api/settings", "/api/disconnect")
        agv_paths = (
            "/api/agv/connection",
            "/api/agv/settings",
            "/api/agv/disconnect",
            "/api/agv/navigate",
            "/api/agv/control",
        )
        if self.path not in (*robot_paths, *agv_paths):
            self._error(HTTPStatus.NOT_FOUND, "接口不存在")
            return
        if self.headers.get_content_type() != "application/json":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请求格式必须是 JSON")
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 4096:
                raise ValueError
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, OSError):
            self._error(HTTPStatus.BAD_REQUEST, "无法读取操作请求")
            return

        if self.path in agv_paths:
            self._handle_agv_post(payload)
            return

        if not self.server.command_pending.acquire(blocking=False):
            self._error(HTTPStatus.CONFLICT, "已有机器人操作进行中")
            return
        acquired = self.server.operation.acquire(blocking=False)
        try:
            if not acquired and self.server.poll_in_progress.is_set():
                # At most one interactive action waits for an in-flight status read.
                controller = self.server.connection.controller
                timeout = (
                    controller.config.io_timeout if controller is not None else 1.0
                )
                acquired = self.server.operation.acquire(timeout=2 * timeout + 0.5)
            if not acquired:
                self._error(HTTPStatus.CONFLICT, "已有机器人操作进行中")
                return
            connection = self.server.connection
            revision = payload.get("connection_id")
            if (self.server.can_configure or revision is not None) and (
                type(revision) is not int or revision != connection.id
            ):
                self._error(HTTPStatus.CONFLICT, "当前连接已变化，请刷新页面后再操作")
            elif self.path == "/api/start":
                self._start(connection, payload)
            elif self.path == "/api/settings":
                self._update_settings(connection, payload)
            elif self.path == "/api/disconnect":
                self._disconnect(connection)
            else:
                self._switch_connection(connection, payload)
        finally:
            if acquired:
                self.server.operation.release()
            self.server.command_pending.release()

    def _switch_connection(self, previous: Connection, payload: dict) -> None:
        if not self.server.can_configure:
            self._error(HTTPStatus.CONFLICT, "当前连接由启动配置文件指定")
            return
        if previous.reconfiguration_locked:
            self._error(
                HTTPStatus.CONFLICT, previous.blocked_reason or "当前配置已锁定"
            )
            return

        controller = previous.controller
        try:
            config = parse_robot_connection(
                payload, controller.config if controller is not None else None
            )
            include_plan_id = payload.get("include_plan_id", True)
            if type(include_plan_id) is not bool:
                raise ValueError("include_plan_id 必须为布尔值")
        except ValueError as exc:
            self._error(HTTPStatus.BAD_REQUEST, str(exc))
            return

        same_endpoint = controller is not None and (
            controller.config.host,
            controller.config.port,
        ) == (config.host, config.port)
        if same_endpoint:
            candidate = controller
            status = self._read_status(
                lambda: candidate.connect(config), previous.feedback
            )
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
                "config": connection.settings(can_configure=True),
                "status": connection.feedback.for_request(include_plan_id),
                "sampled_at": connection.feedback.sampled_at,
            },
        )

    def _update_settings(self, previous: Connection, payload: dict) -> None:
        if not self.server.can_configure:
            self._error(HTTPStatus.CONFLICT, "当前连接由启动配置文件指定")
            return
        if previous.reconfiguration_locked:
            self._error(
                HTTPStatus.CONFLICT, previous.blocked_reason or "当前配置已锁定"
            )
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
            status = self._read_status(
                lambda: controller.update_settings(config), previous.feedback
            )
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
                "config": connection.settings(can_configure=True),
                "status": (
                    connection.feedback.for_request(include_plan_id)
                    if status is not None
                    else None
                ),
                "sampled_at": connection.feedback.sampled_at,
            },
        )

    def _disconnect(self, connection: Connection) -> None:
        if connection.controller is not None:
            connection.controller.disconnect()
        connection = Connection(
            connection.id + 1, connection.controller, connection.allow_start
        )
        self.server.connection = connection
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": connection.settings(can_configure=self.server.can_configure),
                "status": None,
            },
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
        if not is_route_value(payload.get("route_value")):
            self._error(HTTPStatus.BAD_REQUEST, "路由值必须是有符号 32 位整数")
            return
        if payload.get("confirmed") is not True:
            self._error(HTTPStatus.BAD_REQUEST, "请在页面上确认启动")
            return
        connection.feedback.save(None)
        result = controller.start(payload["route_value"])
        result["connection_id"] = connection.id
        result["session_connected"] = connection.session_connected
        code = {
            "started": HTTPStatus.OK,
            "rejected": HTTPStatus.CONFLICT,
            "unknown": HTTPStatus.BAD_GATEWAY,
        }[result["outcome"]]
        self._json(code, result)

    def _agv_error(self, code: int, message: str) -> None:
        connection = self.server.agv_connection
        self._json(
            code,
            {
                "ok": False,
                "message": message,
                "outcome": "rejected",
                "connection_id": connection.id,
                "session_connected": connection.session_connected,
            },
        )

    def _agv_poll_reply(
        self, connection: AgvConnection, status: dict | None = None
    ) -> None:
        payload = {
            "ok": True,
            "connection_id": connection.id,
            "session_connected": connection.session_connected,
        }
        if status is None:
            payload["skipped"] = True
        else:
            payload.update(status=status, sampled_at=connection.feedback.sampled_at)
        self._json(HTTPStatus.OK, payload)

    def _read_agv_status(
        self,
        reader: Callable[[], object],
        feedback: FeedbackSample | None = None,
    ) -> dict | None:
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
        if (
            polling and self.server.agv_command_pending.locked()
        ) or not self.server.agv_operation.acquire(blocking=False):
            if polling and self.server.agv_connection.id != poll_revision:
                self._agv_error(
                    HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请重新加载页面"
                )
            elif polling:
                self._agv_poll_reply(self.server.agv_connection)
            else:
                self._agv_error(HTTPStatus.CONFLICT, "已有 AGV 操作进行中")
            return
        try:
            connection = self.server.agv_connection
            if polling and connection.id != poll_revision:
                self._agv_error(
                    HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请重新加载页面"
                )
                return
            controller = connection.controller
            if controller is None:
                self._agv_error(HTTPStatus.CONFLICT, "请先连接 AGV")
                return
            if not connection.session_connected and (
                polling or self.server.can_configure_agv
            ):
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
            reader = (
                controller.read_status
                if connection.session_connected
                else controller.connect
            )
            status = self._read_agv_status(reader, sample)
            if status is not None:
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
            if not acquired and self.server.agv_poll_in_progress.is_set():
                controller = self.server.agv_connection.controller
                timeout = (
                    (controller.config.recv_timeout_ms / 1000.0)
                    if controller is not None
                    else 3.0
                )
                acquired = self.server.agv_operation.acquire(
                    timeout=min(2 * timeout + 0.5, 10.0)
                )
            if not acquired:
                self._agv_error(HTTPStatus.CONFLICT, "已有 AGV 操作进行中")
                return
            connection = self.server.agv_connection
            revision = payload.get("connection_id")
            if (self.server.can_configure_agv or revision is not None) and (
                type(revision) is not int or revision != connection.id
            ):
                self._agv_error(
                    HTTPStatus.CONFLICT, "当前 AGV 连接已变化，请刷新页面后再操作"
                )
            elif self.path == "/api/agv/connection":
                self._agv_switch_connection(connection, payload)
            elif self.path == "/api/agv/settings":
                self._agv_update_settings(connection, payload)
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
            config = parse_agv_connection(
                payload, controller.config if controller is not None else None
            )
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
        if same_transport:
            candidate = controller
            status = self._read_agv_status(
                lambda: candidate.connect(config), previous.feedback
            )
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
                "config": connection.settings(can_configure=True),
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
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": connection.settings(can_configure=True),
            },
        )

    def _agv_disconnect(self, connection: AgvConnection) -> None:
        if connection.controller is not None:
            connection.controller.disconnect()
        next_connection = AgvConnection(connection.id + 1, connection.controller)
        self.server.agv_connection = next_connection
        self._json(
            HTTPStatus.OK,
            {
                "ok": True,
                "config": next_connection.settings(
                    can_configure=self.server.can_configure_agv
                ),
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
        except AgvError as exc:
            connection.feedback.save(None, error=str(exc))
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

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
        try:
            result = controller.control_navigation(payload.get("action"))
        except ValueError as exc:
            self._agv_error(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except AgvRejected as exc:
            self._agv_error(HTTPStatus.CONFLICT, str(exc))
            return
        except AgvError as exc:
            connection.feedback.save(None, error=str(exc))
            self._agv_error(HTTPStatus.BAD_GATEWAY, str(exc))
            return

        if result.get("status") is not None:
            connection.feedback.save(result["status"])
            result["sampled_at"] = connection.feedback.sampled_at
        result["connection_id"] = connection.id
        result["session_connected"] = connection.session_connected
        self._json(HTTPStatus.OK, result)
