"""E350 pages and FastAPI endpoints. Keep control routes outside the model CORS namespace."""

import hmac
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from . import drive, events, parameters

STATIC = Path(__file__).with_name("static")


def render_panel(template: Path) -> HTMLResponse:
    """Use the same controls and device bindings on the workbench and the manual page."""
    panel = (STATIC / "panel.html").read_text(encoding="utf-8")
    html = template.read_text(encoding="utf-8").replace("<!-- E350_PANEL -->", panel)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


class EnableControl(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    manual: Literal[True]
    torque_min_nm: str
    torque_max_nm: str
    max_rpm: int
    confirmed: Literal[True]


class DisableControl(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    manual: Literal[False]


class ConnectionRevision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: int


class ConnectionSettings(ConnectionRevision):
    host: str
    port: int
    unit: int
    connect_ms: int | None = None
    response_ms: int | None = None
    idle_ms: int | None = None
    poll_ms: int | None = None
    control: EnableControl | DisableControl | None = None


class PickupSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    speed: int = Field(ge=-2000, le=2000)
    limit: int = Field(ge=1, le=65535)
    duration_ms: int = Field(ge=100, le=5000)


class EntrySettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    speed: int = Field(ge=1, le=2000)
    angle: int = Field(ge=1, lt=3600000)
    limit: int = Field(ge=1, le=65535)


class HandshakeSettings(ConnectionRevision):
    action: Literal["save", "enable", "disable", "auto"]
    torque: int | None = Field(default=None, ge=1, le=65535)
    angle: int | None = Field(default=None, ge=1, le=3600000)
    speed: int | None = Field(default=None, ge=1, le=2000)
    cap_steps: bool = False
    pickup: PickupSettings | None = None
    pickup_enabled: bool | None = None
    manual_entry: EntrySettings | None = None
    free_duration_ms: int | None = Field(default=None, ge=100, le=5000)
    timeout_ms: int = Field(ge=1000, le=120000)
    robot_revision: int | None = None
    confirmed: bool = False


class BrowserEvent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    action: Literal["tighten", "loosen", "free", "pickup", "switch", "switch_io"]
    stage: Literal[
        "dialog",
        "confirmed",
        "cancelled",
        "expired",
        "request_failed",
        "request_timeout",
        "pulse_recovered",
        "pulse_lost",
    ]


class DeleteSelection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    start: int
    end: int
    unit: int
    until: int
    expected: int
    confirm: Literal["DELETE"]


class E350Route(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def dispatch(request: Request):
            try:
                if request.method == "POST":
                    if request.headers.get("x-e350-action") != "1":
                        raise HTTPException(403, "请使用 E350 管理接口")
                    if (
                        not 0 <= int(request.headers.get("content-length", "-1")) <= 4096
                        or "transfer-encoding" in request.headers
                    ):
                        raise HTTPException(413, "请求长度无效")
                return await handle(request)
            except HTTPException as exc:
                if request.method == "POST":
                    events.emit("rejected", http=exc.status_code, reason=exc.detail)
                return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
            except (ValueError, RuntimeError) as exc:
                code = 409 if isinstance(exc, RuntimeError) else 400
                reason = str(exc) if getattr(request.state, "manual", False) else type(exc).__name__
                if request.method == "POST":
                    events.emit("rejected", http=code, reason=reason)
                return JSONResponse({"error": str(exc)}, status_code=code)
            except (OSError, sqlite3.Error, KeyError) as exc:
                if request.method == "POST":
                    events.emit("rejected", http=503, reason=type(exc).__name__)
                return JSONResponse({"error": "电批或数据库不可用，请检查设备状态、配置和服务权限"}, status_code=503)

        async def traced(request: Request):
            if request.method != "POST":
                return await dispatch(request)
            with events.operation(request.headers.get("x-e350-trace")) as identifier:
                try:
                    response = await dispatch(request)
                except RequestValidationError:
                    events.emit("rejected", http=422, endpoint=self.path, reason="validation")
                    raise
                except Exception as exc:
                    events.emit("request_error", endpoint=self.path, reason=type(exc).__name__)
                    raise
                response.headers["X-E350-Trace"] = identifier
                if request.scope.get("http_version") == "1.1" and self.path.endswith(("/manual", "/diagnostic")):
                    response.headers["Connection"] = "close"
                if not getattr(request.state, "quiet", False) or response.status_code >= 400:
                    events.emit("response", endpoint=self.path, http=response.status_code)
                return response

        return traced


def mount_e350(app: FastAPI, runtime):
    service = runtime.e350
    router = APIRouter(prefix="/e350/api", tags=["E350"], route_class=E350Route)
    events.emit("online", configured=bool(service.address), enabled=service.enabled, unit=service.unit)

    def operator(request):
        return request.client.host == service.operator or service.in_lan(request.client.host)

    def require_operator(request):
        if not operator(request):
            raise HTTPException(403, "操作电脑未授权")

    def trusted(request):
        return request.client is not None and (request.client.host == "127.0.0.1" or service.in_lan(request.client.host))

    def history_admin(request):
        return service.admin is not None and trusted(request)

    def require_history():
        if not service.recorder:
            raise HTTPException(409, "请先在 MDDriver 工作台设置 E350 连接")

    @router.get("/status")
    def status(request: Request):
        authorized = operator(request)
        with service.settings_lock:
            controller = service.controller if authorized and service.enabled else None
            info = service.info()
            control = controller.state() if controller else None
        return {
            **info,
            "can_configure": authorized,
            "can_authorize": authorized and trusted(request),
            "live": bool(controller),
            "control": control,
            "robot_revision": runtime.connection.id,
            "robot_connected": runtime.connection.session_connected,
            "idle": bool(controller and runtime.task_queue.paused_and_idle and not runtime.workflow_command.locked()),
        }

    @router.post("/diagnostic")
    def diagnostic(request: Request, body: BrowserEvent):
        """Operator UI markers only. This endpoint cannot submit or renew an action."""
        require_operator(request)
        request.state.quiet = True
        events.emit("browser", action=body.action, stage=body.stage)
        return {"ok": True}

    @router.post("/handshake")
    def handshake(request: Request, body: HandshakeSettings):
        require_operator(request)
        events.emit("handshake_request", action=body.action, timeout_ms=body.timeout_ms)
        service.set_handshake(runtime, body)
        if body.action == "auto":
            service.maintain_handshake(runtime)
        return status(request)

    @router.post("/connection")
    def connect(request: Request, body: ConnectionSettings):
        """Verify the E350 unit using FC03 before saving its TCP endpoint."""
        require_operator(request)
        if body.control is not None and not trusted(request):
            raise HTTPException(403, "当前电脑不可更改控制授权")
        service.update(body, trusted(request))
        return status(request)

    @router.post("/disconnect")
    def disconnect(request: Request, body: ConnectionRevision):
        require_operator(request)
        service.update(body, trusted(request), disconnect=True)
        return status(request)

    @router.get("/metrics")
    def metrics(request: Request, unit: int | None = Query(None, ge=1, le=127)):
        if request.headers.get("x-e350-action") != "1":
            raise HTTPException(403, "请通过管理接口读取")
        with service.monitor.lock:
            _, address, revision = service.target()
            return {**service.monitor.sample(address, revision, unit or service.unit), "revision": revision}

    @router.get("/parameters")
    def read_parameters(request: Request, group: str | None = None, task: int = Query(0, ge=0, le=15)):
        """Field metadata or read one group in raw integer register units."""
        if group is None:
            with service.settings_lock:
                return parameters.schema(service.controller.limits if service.controller else None)
        if request.headers.get("x-e350-action") != "1":
            raise HTTPException(403, "请通过管理接口读取")
        with service.monitor.lock:
            _, address, revision = service.target()

            def read(register, count):
                service.target()
                return service.monitor.read(address, revision, service.unit, register, count)

            result = parameters.snapshot(group, task, read)
            return {**result, "revision": revision}

    @router.get("/history")
    def history(request: Request):
        require_history()
        return dict(
            service.store.query(request.url.query),
            stations=service.recorder.units,
            states=service.recorder.states.copy(),
            can_configure=operator(request),
            can_delete=history_admin(request),
        )

    @router.get("/history.csv")
    def export(request: Request):
        require_history()
        return StreamingResponse(
            service.store.query(request.url.query, export=True),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="E350-history.csv"'},
        )

    @router.post("/history/delete")
    def delete(request: Request, selection: DeleteSelection):
        """Administrator only. Delete exactly the reviewed snapshot, retaining progress and audit."""
        if request.client is None or not history_admin(request) or not hmac.compare_digest(
            request.headers.get("authorization", "").encode(), ("Bearer " + service.admin).encode()
        ):
            raise HTTPException(403, "管理员验证失败或未启用")
        require_history()
        count = service.store.delete(**selection.model_dump(exclude={"confirm"}), actor="admin@" + request.client.host)
        return {"ok": True, "deleted": count}

    @router.post("/recording")
    def recording(request: Request, units: list[object]):
        require_history()
        require_operator(request)
        with service.recorder.lock:
            if service.unit not in units:
                raise ValueError("请保留当前电批的采集站号")
            service.recorder.configure(units)
        return {"ok": True}

    @router.get("/manual/state")
    def manual_state(request: Request):
        require_operator(request)
        controller = service.controller
        if not controller or not service.enabled:
            raise HTTPException(403, "未启用真机调试")
        return controller.state()

    @router.post("/manual")
    def manual(request: Request, body: dict):
        action = body.get("action")
        known = isinstance(action, str) and action in (*drive.WRITES, "stop", "inspect", "pulse")
        request.state.manual = True
        request.state.quiet = action == "pulse"
        if not request.state.quiet:
            events.emit(
                "request",
                action=action if known else "invalid",
                paused_idle=runtime.task_queue.paused_and_idle,
                handshake=service.handshake.enabled,
            )
        require_operator(request)
        controller = service.controller
        if not controller or not service.enabled:
            raise HTTPException(403, "未启用真机调试")
        if not isinstance(action, str):
            raise ValueError("请求缺少操作名称")
        if action == "factory" and not trusted(request):
            raise HTTPException(403, "当前电脑不可恢复出厂")
        if action in drive.WRITES:
            from ..web import DeviceService

            # Serialize the transition into manual mode with resume and direct starts.
            if not service.interlock.acquire(blocking=False):
                raise RuntimeError("已有操作正在执行")
            try:
                if service.handshake.enabled:
                    raise RuntimeError("请先进入手动调试，暂停机器人握手")
                if not runtime.task_queue.paused_and_idle or not runtime.workflow_command.acquire(blocking=False):
                    raise RuntimeError("请先暂停调度并确认无运行任务")
                try:
                    if not DeviceService(runtime)._connection_change_allowed():
                        raise RuntimeError("未确认机械臂和 AGV 空闲，无法调试电批")
                    if controller is not service.controller:
                        raise RuntimeError("电批连接已变化")
                    controller.submit(body)
                finally:
                    runtime.workflow_command.release()
            finally:
                service.interlock.release()
        elif action == "stop":
            service.handshake.request_stop()
            controller.submit(body)
        else:
            if service.handshake.enabled:
                raise RuntimeError("机器人握手已启用，请先进入手动调试")
            controller.submit(body)
        return controller.state()

    app.include_router(router)

    @app.get("/e350", include_in_schema=False)
    @app.get("/e350/{resource:path}", include_in_schema=False)
    def page(resource: str = ""):
        if resource == "":
            return RedirectResponse("/tasks#e350")
        if resource == "manual/live":
            return RedirectResponse("/e350/manual")
        if resource == "manual":
            return render_panel(STATIC / "manual.html")
        if resource == "history":
            return FileResponse(STATIC / "history.html", headers={"Cache-Control": "no-store"})
        if resource not in {"history.js", "history.css", "style.css"}:
            raise HTTPException(404)
        return FileResponse(STATIC / resource)
