"""E350 pages and FastAPI endpoints. Keep control routes outside the model CORS namespace."""

import hmac
import sqlite3
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

STATIC = Path(__file__).with_name("static")
PAGES = {"manual": "manual.html", "history": "history.html"}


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


class ConnectionSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    revision: int
    host: str
    port: int
    unit: int
    control: EnableControl | DisableControl | None = None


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
                return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
            except (ValueError, RuntimeError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=409 if isinstance(exc, RuntimeError) else 400)
            except (OSError, sqlite3.Error, KeyError):
                return JSONResponse({"error": "电批或数据库不可用，请检查设备状态、配置和服务权限"}, status_code=503)

        return dispatch


def mount_e350(app: FastAPI, runtime):
    service = runtime.e350
    router = APIRouter(prefix="/e350/api", tags=["E350"], route_class=E350Route)

    def operator(request):
        return request.client.host == service.operator

    def require_operator(request):
        if not operator(request):
            raise HTTPException(403, "操作电脑未授权")

    def local_admin(request):
        return service.admin is not None and request.client.host == "127.0.0.1"

    def require_history():
        if not service.recorder:
            raise HTTPException(409, "请先在 MDDriver 工作台设置 E350 连接")

    @router.get("/status")
    def status(request: Request):
        authorized = operator(request)
        with service.settings_lock:
            controller = service.controller if authorized else None
            info = service.info()
            control = controller.state() if controller else None
        return {
            **info,
            "can_configure": authorized,
            "can_authorize": authorized and request.client.host == "127.0.0.1",
            "live": bool(controller),
            "control": control,
            "idle": bool(controller and runtime.task_queue.paused_and_idle and not runtime.workflow_command.locked()),
        }

    @router.post("/connection")
    def connect(request: Request, body: ConnectionSettings):
        """Verify the E350 unit using FC03 before saving its TCP endpoint."""
        require_operator(request)
        if body.control is not None and request.client.host != "127.0.0.1":
            raise HTTPException(403, "仅本机操作员可更改控制授权")
        service.update(body, request.client.host == "127.0.0.1")
        return status(request)

    @router.get("/metrics")
    def metrics(request: Request, unit: int | None = Query(None, ge=1, le=127)):
        if request.headers.get("x-e350-action") != "1":
            raise HTTPException(403, "请通过管理接口读取")
        with service.monitor.lock:
            _, address, revision = service.target()
            return {**service.monitor.sample(address, revision, unit or service.unit), "revision": revision}

    @router.get("/history")
    def history(request: Request):
        require_history()
        return dict(
            service.store.query(request.url.query),
            stations=service.recorder.units,
            states=service.recorder.states.copy(),
            can_configure=operator(request),
            can_delete=local_admin(request),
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
        """Local administrator only. Delete exactly the reviewed snapshot, retaining progress and audit."""
        if not local_admin(request) or not hmac.compare_digest(
            request.headers.get("authorization", "").encode(), ("Bearer " + service.admin).encode()
        ):
            raise HTTPException(403, "管理员验证失败或未在本机启用")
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
        if not controller:
            raise HTTPException(403, "未启用真机调试")
        return controller.state()

    @router.post("/manual")
    def manual(request: Request, body: dict):
        require_operator(request)
        controller = service.controller
        if not controller:
            raise HTTPException(403, "未启用真机调试")
        if body.get("action") in ("switch", "tighten", "loosen"):
            from ..web import DeviceService

            # Serialize the transition into manual mode with resume and direct starts.
            if not service.interlock.acquire(blocking=False):
                raise RuntimeError("已有操作正在执行")
            try:
                if not runtime.task_queue.paused_and_idle or not runtime.workflow_command.acquire(blocking=False):
                    raise RuntimeError("请先暂停调度并确认无运行任务")
                try:
                    if not DeviceService(runtime)._connection_change_allowed():
                        raise RuntimeError("未确认机械臂和 AGV 空闲，无法调试电批")
                    controller.submit(body)
                finally:
                    runtime.workflow_command.release()
            finally:
                service.interlock.release()
        else:
            controller.submit(body)
        return controller.state()

    app.include_router(router)

    @app.get("/e350", include_in_schema=False)
    @app.get("/e350/{resource:path}", include_in_schema=False)
    def page(resource: str = ""):
        if resource in ("", "manual/live"):
            return RedirectResponse("/tasks#e350")
        if resource in PAGES:
            return FileResponse(STATIC / PAGES[resource])
        if resource not in {"history.js", "manual.js", "history.css", "manual.css", "style.css"}:
            raise HTTPException(404)
        return FileResponse(STATIC / resource)
