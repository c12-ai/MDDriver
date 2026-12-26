"""FastAPI application of MDDriver: every route (robot, AGV, task queue, cameras, vision, preview, pages).

* /api/*      - the flow API used by the /tasks console and by schedulers; replies keep the original shapes.
* /api/v1/*   - the model-facing API: camera photos and streams, frame bundles, vision tasks, event streams.
* /preview*   - the human viewing page and its streams, behind the preview switch on /tasks.

Device operations are synchronous functions run in the worker thread pool, so a client that disconnects never
interrupts a robot or AGV handshake half way. Only waiting (streams, long polls, SSE) runs on the event loop.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from typing import Literal

from anyio import to_thread
from fastapi import APIRouter, FastAPI, Header, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .cameras import CameraError, CameraHubProtocol
from .schemas import AGV_STATUS_QUERY, GET_MODELS, POST_MODELS, STATUS_QUERY, request_body
from .task_queue import QueueConflict
from .vision import CaptureStore, VisionCoordinator, VisionError
from .web import (
    AGV_POST,
    ASSETS,
    PREVIEW_STATE,
    QUEUE_POST,
    ROBOT_POST,
    STATIC,
    TASK_ASSETS,
    TASK_SUBMISSIONS,
    DeviceService,
    MDDriverRuntime,
)

JSON_TYPE = "application/json; charset=utf-8"
MAX_BODY = 8192
THREAD_TOKENS = 64  # worker threads: long polls and device calls must never starve stop/pause requests
KEEPALIVE_SECONDS = 15.0
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
CSP = "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
DOC_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})
CORS_EXPOSE = "X-Timestamp-Ms, X-Capture-Id, X-Frame-Count, X-Camera, X-Capture-Ts-Ms, X-Button-Pressed-Ts-Ms"
DENIED_GET = "请从允许的网段访问服务的监听地址"
DENIED_POST = "操作请求必须来自允许的网段和来源"
POST_SUMMARIES = {
    "/api/connection/save": "保存已验证的机械臂地址和端口",
    "/api/agv/connection/save": "保存已验证的 AGV 地址和端口",
    "/api/connection": "切换或建立机械臂连接",
    "/api/settings": "热更新机械臂运行参数",
    "/api/disconnect": "断开机械臂会话",
    "/api/start": "按路由值启动机械臂（仅非流程模式）",
    "/api/write": "写入单个机械臂输入（仅非流程模式）",
    "/api/programs/start": "下发联锁机械臂程序（按需导航、IDLE 与标定）",
    "/api/robot/control": "暂停、继续、停止、清错或设置速度",
    "/api/agv/connection": "切换或建立 AGV 连接",
    "/api/agv/settings": "热更新 AGV 常用站点",
    "/api/agv/disconnect": "断开 AGV 会话",
    "/api/agv/navigate": "下发 AGV 站点导航（流程模式下带联锁）",
    "/api/agv/control": "AGV 暂停、恢复、取消导航或清错",
    "/api/tasks": "提交队列任务（program、home、navigate、vision）",
    "/api/tasks/program-15": "提交程序 15 任务（当前工位执行，不自动导航）",
    "/api/tasks/reorder": "调整等待任务顺序",
    "/api/tasks/cancel": "取消等待中的任务",
    "/api/tasks/pause": "暂停任务调度",
    "/api/tasks/resume": "恢复任务调度",
    "/api/tasks/recover": "现场核对后取消等待任务并恢复控制",
    PREVIEW_STATE: "开启或关闭人工预览",
}
Kind = Literal["rgb", "depth", "ir"]
DecisionAction = Literal[
    "pass",
    "retry_power",
    "retry_capture",
    "retry_button",
    "stage_error",
    "fail",
    "abort",
    "retry_action",
    "reshoot",
    "handover",
]
VisionStage = Literal[
    "queued",
    "starting",
    "waiting_capture_trigger",
    "capturing",
    "awaiting_receipt",
    "awaiting_decision",
    "retrying",
    "completed",
    "failed",
    "unknown",
    "cancelled",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ModeRequest(Strict):
    kind: Kind = "rgb"
    width: int
    height: int
    fps: int


class AliasRequest(Strict):
    name: str


class BurstRequest(Strict):
    kind: Kind = "rgb"
    duration_sec: float = Field(2.5, ge=0.1, le=10)
    pre_roll_sec: float = Field(0.0, ge=0, le=3)
    max_frames: int = Field(120, ge=1, le=300)


class VisionTaskRequest(Strict):
    """Start robot plan 11 (button) or 12 (power / stage photo) and wait for the model's verdicts."""

    confirmed: bool
    program_id: Literal[11, 12]
    int2: int | None = Field(None, description="Plate number for plan 11 (1 or 2).")
    int3: int | None = Field(None, description="Plan 12: 1 power on/off photo, 2 stage placement photo.")
    request_id: str | None = Field(None, min_length=1, max_length=128)
    callback_url: str | None = Field(None, description="Exact URL on the configured callback allowlist.")
    max_attempts: int | None = Field(None, ge=1, le=10)
    force_calibration: StrictBool | None = Field(
        None, description="Force BitIn12=True (force-control calibration) even if already calibrated at LM1."
    )
    max_reshoots: int | None = Field(
        None, ge=0, le=10, description="Re-shots at the same pose when the photo was not received."
    )
    decision_timeout_sec: float | None = Field(None, ge=1, le=600)
    trigger_timeout_sec: float | None = Field(None, ge=5, le=600)
    duration_sec: float | None = Field(None, ge=0.2, le=10)
    pre_roll_sec: float | None = Field(None, ge=0, le=3)
    max_frames: int | None = Field(None, ge=1, le=300)
    pulse_seconds: float | None = Field(None, ge=0.05, le=5)
    power_int2: int | None = Field(None, description="Plan 2 argument when retrying power: 1 on (default), 0 off.")


class TaskEvent(BaseModel):
    event: str
    task_id: str
    kind: str
    request_id: str | None
    event_seq: int
    occurred_at: float
    deadline: float | None
    state: str | None = None
    stage: str | None = None
    attempt: int | None = None
    message: str | None = None
    capture_seq: int | None = None
    current_capture: dict | None = None
    allowed_actions: list[str] | None = None
    verdict: str | None = None


def callbacks(name: str):
    router = APIRouter()

    @router.post("{$request.body#/callback_url}", name=name, operation_id=name, status_code=204)
    def receive(
        event: TaskEvent,
        webhook_id: str = Header(),
        webhook_timestamp: int = Header(),
        webhook_signature: str | None = Header(None),
    ):
        """Persist by webhook-id before returning 2xx. Use /ack and /decision separately."""

    return router.routes


class AckRequest(Strict):
    """Did the requester receive the photo? received=false makes the service shoot again at the same pose."""

    capture_seq: int
    received: bool
    reason: str | None = Field(None, max_length=500)


class DecisionRequest(Strict):
    """The model's verdict for one capture.

    pass: accepted (power on/off pressed, button pressed, stage placed correctly); the plan ends, BitIn20.
    retry_power (alias retry_action): plan 12 / int3=1, button not pressed: end the plan, recalibrate force
    control and run power again. `param` 0 / 1 overrides the task's power_int2 for that retry (off / on).
    retry_button (alias retry_action): plan 11, button not pressed: BitIn21, the robot presses again without
    ending the plan. stage_error (alias handover): plan 12 / int3=2, the stage is misplaced: the plan ends
    normally (BitIn20) and the model arranges the next tasks.
    retry_capture (alias reshoot): shoot again at the same pose. fail / abort: stop with an error.
    """

    capture_seq: int
    action: DecisionAction
    param: StrictInt | None = None
    reason: str | None = Field(None, max_length=500)


def _close_frames(frames: Iterator[tuple[int, bytes]]) -> None:
    """Close a frame generator so its camera client is released, even if a worker thread is still inside it."""
    close = getattr(frames, "close", None)
    for _ in range(100):
        try:
            if close is not None:
                close()
            return
        except ValueError:  # "generator already executing": the last next() has not returned yet
            sleep(0.05)


def _next_frame(frames: Iterator[tuple[int, bytes]]) -> tuple[int, bytes] | None:
    return next(frames, None)


def _multipart(timestamp_ms: int, jpeg: bytes) -> bytes:
    head = (
        f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\nX-Timestamp-Ms: {timestamp_ms}\r\n\r\n"
    )
    return head.encode("ascii") + jpeg + b"\r\n"


def json_response(code: int, payload: dict) -> Response:
    return Response(json.dumps(payload, ensure_ascii=False).encode("utf-8"), status_code=code, media_type=JSON_TYPE)


def sse(event: str, data: dict, event_id: int | None = None) -> bytes:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


class GuardMiddleware:
    """Network, Host and same-origin checks plus security headers and CORS, as one streaming-safe ASGI layer.

    * Every request must come from the allowed network (--lan-network).
    * Pages and /api/* must use the listen address as Host (DNS rebinding) and POSTs must be same-origin, or
      carry no Origin at all in managed mode (scripts, models).
    * Only /api/v1/* answers cross-origin requests; the device controls never get CORS headers.
    """

    def __init__(self, app: ASGIApp, runtime: MDDriverRuntime) -> None:
        self.app = app
        self.runtime = runtime

    def _denied(self, scope: Scope, headers: Headers) -> str | None:
        runtime = self.runtime
        path, method = scope["path"], scope["method"]
        client_ip = scope["client"][0] if scope.get("client") else ""
        message = DENIED_POST if method == "POST" else DENIED_GET
        if not runtime.client_allowed(client_ip):
            return message
        if path.startswith("/api/v1/"):
            return None
        server = scope.get("server") or ("", 0)
        host = runtime.allowed_host(client_ip, headers.getlist("host"), str(server[0]), int(server[1] or 0))
        if host is None:
            return message
        if method == "POST":
            origin = headers.getlist("origin")
            if origin != [f"http://{host}"] and (origin or not runtime.managed):
                return message
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        headers = Headers(scope=scope)
        cross_origin = path.startswith("/api/v1/") and headers.get("origin") is not None

        async def guarded_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out.setdefault("Cache-Control", "no-store")
                out["X-Content-Type-Options"] = "nosniff"
                if path not in DOC_PATHS:
                    out.setdefault("Content-Security-Policy", CSP)
                if cross_origin:
                    out["Access-Control-Allow-Origin"] = "*"
                    out["Access-Control-Expose-Headers"] = CORS_EXPOSE
            await send(message)

        if scope["method"] == "OPTIONS" and path.startswith("/api/v1/"):
            reply = Response(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": "*",
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Headers": headers.get("access-control-request-headers", "*"),
                    "Access-Control-Max-Age": "600",
                },
            )
            await reply(scope, receive, guarded_send)
            return
        denied = self._denied(scope, headers)
        if denied is not None:
            if scope["method"] == "POST" and path.startswith("/e350/api/"):
                from .e350 import events

                with events.operation(headers.get("x-e350-trace")):
                    events.emit("access_denied", http=403)
            reply = json_response(HTTPStatus.FORBIDDEN, self.runtime.robot_error_payload(denied))
            await reply(scope, receive, guarded_send)
            return
        await self.app(scope, receive, guarded_send)


def create_fastapi_app(runtime: MDDriverRuntime) -> FastAPI:
    shutdown = runtime.shutdown_event

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        to_thread.current_default_thread_limiter().total_tokens = THREAD_TOKENS
        yield
        shutdown.set()  # ends open streams so the server can exit

    app = FastAPI(title="MDDriver", version="2.0", lifespan=lifespan)
    app.add_middleware(GuardMiddleware, runtime=runtime)
    if runtime.e350:
        from .e350.routes import mount_e350

        mount_e350(app, runtime)
    fallback_store = CaptureStore()

    def hub() -> CameraHubProtocol:
        if runtime.camera_hub is None:
            raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, "未配置相机服务")
        return runtime.camera_hub

    def store() -> CaptureStore:
        return runtime.vision.captures if runtime.vision is not None else fallback_store

    @app.exception_handler(CameraError)
    async def camera_error(_: Request, exc: CameraError) -> Response:
        return json_response(exc.status, {"ok": False, "error": exc.message})

    @app.exception_handler(VisionError)
    async def vision_error(_: Request, exc: VisionError) -> Response:
        return json_response(exc.status, {"ok": False, "error": exc.message})

    async def mjpeg(
        frames: Iterator[tuple[int, bytes]], stop: Event, after: Callable[[], object] | None = None
    ) -> AsyncIterator[bytes]:
        try:
            while not shutdown.is_set():
                item = await run_in_threadpool(_next_frame, frames)
                if item is None:
                    break
                yield _multipart(*item)
        finally:
            stop.set()  # the camera loop ends within half a second and releases the camera
            Thread(target=_close_frames, args=(frames,), daemon=True).start()
            if after is not None:
                after()

    def stream_response(ident: str, kind: str, *, clean: bool, gate_stop=None, after=None) -> StreamingResponse:
        stop = Event()
        frames = hub().stream_frames(
            ident,
            kind,
            clean=clean,
            should_stop=lambda: stop.is_set() or shutdown.is_set() or (gate_stop is not None and gate_stop()),
        )
        return StreamingResponse(
            mjpeg(frames, stop, after),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={"Cache-Control": "no-store"},
        )

    # ------------------------------------------------------------------ model API: cameras
    @app.get("/api/v1/cameras", tags=["cameras"])
    def list_cameras() -> dict:
        return {"cameras": hub().list_cameras()}

    @app.post("/api/v1/cameras/rescan", tags=["cameras"])
    def rescan_cameras() -> dict:
        return {"cameras": hub().rescan()}

    @app.post("/api/v1/cameras/{camera_id}/mode", tags=["cameras"])
    def set_mode(camera_id: str, body: ModeRequest) -> dict:
        return {"ok": True, "stream": hub().set_mode(camera_id, body.kind, body.width, body.height, body.fps)}

    @app.post("/api/v1/cameras/{camera_id}/alias", tags=["cameras"])
    def set_alias(camera_id: str, body: AliasRequest) -> dict:
        return {"ok": True, **hub().set_alias(camera_id, body.name)}

    @app.get("/api/v1/cameras/{camera_id}/photo", tags=["cameras"], response_class=Response)
    def photo(camera_id: str, kind: Kind = "rgb") -> Response:
        """A fresh clean JPEG captured after the request; X-Timestamp-Ms is its capture time."""
        jpeg, timestamp = hub().capture_photo(camera_id, kind, clean=True)
        return Response(
            jpeg,
            media_type="image/jpeg",
            headers={
                "X-Timestamp-Ms": str(timestamp),
                "X-Camera": hub().name_of(camera_id),
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/v1/cameras/{camera_id}/stream", tags=["cameras"], response_class=StreamingResponse)
    def stream(camera_id: str, kind: Kind = "rgb") -> StreamingResponse:
        """Clean MJPEG; every part carries X-Timestamp-Ms."""
        return stream_response(camera_id, kind, clean=True)

    @app.post("/api/v1/cameras/{camera_id}/burst", tags=["cameras"], response_class=Response)
    def burst(camera_id: str, body: BurstRequest | None = None) -> Response:
        """Timestamped JPEG frame bundle (zip: manifest.json + frames/<index>_<ts_ms>.jpg)."""
        body = body or BurstRequest()
        zip_bytes, photo_jpeg, manifest = hub().capture_burst_zip(
            camera_id,
            body.kind,
            duration_sec=body.duration_sec,
            pre_roll_sec=body.pre_roll_sec,
            max_frames=body.max_frames,
        )
        capture_id = store().put(zip_bytes, photo_jpeg, manifest)
        return Response(
            zip_bytes,
            media_type="application/zip",
            headers={
                "X-Capture-Id": capture_id,
                "X-Frame-Count": str(manifest["frame_count"]),
                "Content-Disposition": f'attachment; filename="{manifest["camera"]}_{manifest["trigger_ts_ms"]}.zip"',
            },
        )

    # ------------------------------------------------------------------ model API: vision tasks
    def queue():
        if runtime.task_queue is None or runtime.vision is None:
            raise VisionError(HTTPStatus.SERVICE_UNAVAILABLE, "未启用流程 API")
        return runtime.task_queue

    def vision_coordinator() -> VisionCoordinator:
        queue()
        assert runtime.vision is not None
        return runtime.vision

    def with_task(view: dict) -> dict:
        queued = runtime.task_queue.task_view(view["task_id"]) if runtime.task_queue is not None else None
        return {**view, "task": queued["task"] if queued else None}

    @app.get("/api/task-receipts", tags=["tasks"], summary="按原请求号查本机受理回执")
    def receipt(request_id: str):
        if not 1 <= len(request_id) <= 128:
            return json_response(400, {"ok": False, "message": "请求号无效"})
        task = queue().request_view(request_id)
        if task is None:
            return json_response(404, {"ok": False, "message": "未找到请求回执，勿自动重发"})
        return {"task": task, "generation": runtime.events.generation}

    @app.get("/api/tasks/{task_id}/deliveries", tags=["tasks"])
    def deliveries(task_id: str):
        """Delivery receipts, including after restart. No callback address or credentials returned."""
        items = runtime.webhooks.store.report(task_id) if runtime.webhooks else []
        if not items:
            return json_response(404, {"ok": False, "message": "无回调记录"})
        return {"task_id": task_id, "deliveries": items}

    @app.post("/api/v1/vision-tasks", status_code=202, tags=["vision"], callbacks=callbacks("vision_update"))
    def submit_vision_task(body: VisionTaskRequest) -> dict:
        """Queue a plan 11 / 12 run. The service drives the robot, shoots when it signals, then waits for
        POST .../decision before telling the robot how to go on."""
        payload = {"kind": "vision", **body.model_dump(exclude_none=True)}
        try:
            task = queue().submit(payload)
        except ValueError as exc:
            raise VisionError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
        except QueueConflict as exc:
            raise VisionError(HTTPStatus.CONFLICT, str(exc)) from exc
        return {
            "task_id": task.id,
            "status_url": f"/api/v1/vision-tasks/{task.id}",
            "task": task.view(),
            **task.delivery_info(),
        }

    @app.get("/api/v1/vision-tasks/{task_id}", tags=["vision"])
    async def vision_task(
        task_id: str, wait_state: VisionStage | None = None, timeout: float = Query(0, ge=0, le=60)
    ) -> dict:
        """Task state. With wait_state, long-poll up to `timeout` seconds until that stage (or the end)."""
        vision = vision_coordinator()
        if wait_state:
            view = await vision.wait_for_stage_async(task_id, wait_state, timeout, runtime.events, shutdown)
        else:
            view = vision.view(task_id)
        if view is None:
            raise VisionError(HTTPStatus.NOT_FOUND, "视觉任务不存在或已超出保留范围")
        return with_task(view)

    @app.get("/api/v1/vision-tasks/{task_id}/events", tags=["vision"], response_class=StreamingResponse)
    async def vision_task_events(task_id: str) -> StreamingResponse:
        """Server-sent events for one vision task: a `vision_task` event now and on every change, closed at the end."""
        vision = vision_coordinator()
        if vision.view(task_id) is None:
            raise VisionError(HTTPStatus.NOT_FOUND, "视觉任务不存在或已超出保留范围")

        async def events() -> AsyncIterator[bytes]:
            async with runtime.events.subscribe() as bus:
                view = vision.view(task_id)  # read after subscribing, so no change is missed
                last_ping = monotonic()
                while view is not None:
                    yield sse("vision_task", with_task(view))
                    if view["finished"]:
                        return
                    while not shutdown.is_set():
                        try:
                            _, event, data = await asyncio.wait_for(bus.get(), timeout=1.0)
                        except TimeoutError:
                            if monotonic() - last_ping >= KEEPALIVE_SECONDS:
                                last_ping = monotonic()
                                yield b": keepalive\n\n"
                            continue
                        if event == "vision_task" and data.get("task_id") == task_id:
                            view = data
                            break
                    else:
                        return

        return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.post("/api/v1/vision-tasks/{task_id}/ack", tags=["vision"])
    def vision_ack(task_id: str, body: AckRequest) -> dict:
        """Confirm the photo arrived (received=true -> awaiting_decision) or ask for a re-shoot (false)."""
        return {"ok": True, **vision_coordinator().ack_receipt(task_id, body.capture_seq, body.received, body.reason)}

    @app.post("/api/v1/vision-tasks/{task_id}/decision", tags=["vision"])
    def vision_decision(task_id: str, body: DecisionRequest) -> dict:
        decision = vision_coordinator().submit_decision(task_id, body.capture_seq, body.action, body.param, body.reason)
        return {"ok": True, "decision": decision}

    def _capture_headers(record) -> dict[str, str]:
        manifest = record.manifest
        headers = {}
        if manifest.get("capture_ts_ms") is not None:
            headers["X-Capture-Ts-Ms"] = str(manifest["capture_ts_ms"])
        if manifest.get("button_pressed_ts_ms") is not None:
            headers["X-Button-Pressed-Ts-Ms"] = str(manifest["button_pressed_ts_ms"])
        return headers

    def _capture(capture_id: str):
        record = store().get(capture_id)
        if record is None:
            raise VisionError(HTTPStatus.NOT_FOUND, "抓拍不存在或已超出保留范围")
        return record

    @app.get("/api/v1/captures/{capture_id}", tags=["vision"], response_class=Response)
    def capture_zip(capture_id: str) -> Response:
        record = _capture(capture_id)
        return Response(
            record.zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{capture_id}.zip"', **_capture_headers(record)},
        )

    @app.get("/api/v1/captures/{capture_id}/manifest", tags=["vision"])
    def capture_manifest(capture_id: str) -> dict:
        return _capture(capture_id).manifest

    @app.get("/api/v1/captures/{capture_id}/photo", tags=["vision"], response_class=Response)
    def capture_photo(capture_id: str) -> Response:
        record = _capture(capture_id)
        return Response(record.photo, media_type="image/jpeg", headers=_capture_headers(record))

    # ------------------------------------------------------------------ event stream (one connection for the console)
    @app.get("/api/v1/events", tags=["events"], response_class=StreamingResponse)
    async def events(heartbeat: bool = False) -> StreamingResponse:
        """Server-sent events: `snapshot` first, then `queue`, `vision_task`, `preview`, `task_report`, `robot`
        and `agv` as they change. One connection replaces the console's polling."""

        async def stream() -> AsyncIterator[bytes]:
            async with runtime.events.subscribe(global_stream=True) as bus:
                sequence = runtime.events.sequence
                snapshot = runtime.sse_snapshot()  # taken after subscribing, so no change is missed
                yield sse("snapshot", snapshot)
                last = {name: json.dumps(snapshot[name], sort_keys=True) for name in ("robot", "agv")}
                last_tick = last_ping = monotonic()
                while not shutdown.is_set():
                    try:
                        seq, event, data = await asyncio.wait_for(bus.get(), timeout=1.0)
                        if seq <= sequence:
                            continue
                        if seq != sequence + 1:
                            # Coalescing dropped a message. Re-establish the view before accepting deltas.
                            sequence = runtime.events.sequence
                            snapshot = runtime.sse_snapshot()
                            last = {name: json.dumps(snapshot[name], sort_keys=True) for name in ("robot", "agv")}
                            yield sse("snapshot", snapshot, sequence)
                        else:
                            sequence = seq
                            yield sse(event, data, seq)
                    except TimeoutError:
                        pass
                    now = monotonic()
                    if now - last_tick >= 1.0:
                        last_tick = now
                        for name, payload in (("robot", runtime.robot_push()), ("agv", runtime.agv_push())):
                            text = json.dumps(payload, sort_keys=True)
                            if text != last[name]:
                                last[name] = text
                                yield sse(name, payload)
                    if now - last_ping >= KEEPALIVE_SECONDS:
                        last_ping = now
                        yield b": keepalive\n\n"
                        if heartbeat:
                            yield sse("heartbeat", {})

        return StreamingResponse(stream(), media_type="text/event-stream", headers=SSE_HEADERS)

    # ------------------------------------------------------------------ flow API: GET
    def reply(service: DeviceService) -> Response:
        assert service.result is not None
        return json_response(*service.result)

    def call(path: str, method: str, *args: str) -> Response:
        service = DeviceService(runtime, path)
        getattr(service, method)(*args)
        return reply(service)

    def add_get(path: str, method: str, tag: str, summary: str, *, query: list | None = None) -> None:
        if query is not None:

            def handler(request: Request) -> Response:
                return call(path, method, request.url.query)

        else:

            def handler() -> Response:
                return call(path, method)

        app.add_api_route(
            path,
            handler,
            methods=["GET"],
            tags=[tag],
            summary=summary,
            response_class=Response,
            responses={200: {"model": GET_MODELS[path]}},
            openapi_extra={"parameters": query} if query else None,
        )

    add_get("/api/health", "health", "system", "健康检查（流程 API 模式）")
    add_get("/api/programs", "programs", "system", "机械臂程序目录")
    add_get("/api/plates", "plates", "system", "测试盘目录")
    add_get("/api/config", "robot_config", "robot", "机械臂连接与配置")
    add_get("/api/status", "robot_status", "robot", "机械臂状态（含轮询参数）", query=STATUS_QUERY)
    add_get("/api/agv/config", "agv_config", "agv", "AGV 连接与配置")
    add_get("/api/agv/status", "agv_status", "agv", "AGV 状态（含轮询参数）", query=AGV_STATUS_QUERY)
    add_get("/api/tasks/current", "tasks_current", "tasks", "最近一次直接任务的结果")
    add_get("/api/tasks", "tasks_list", "tasks", "任务队列")
    add_get(PREVIEW_STATE, "preview_state", "preview", "人工预览开关状态")

    @app.get(
        "/api/tasks/{task_id}",
        tags=["tasks"],
        summary="单个队列任务",
        response_class=Response,
        responses={200: {"model": GET_MODELS["/api/tasks/{task_id}"]}},
    )
    def task_item(task_id: str) -> Response:
        return call(f"/api/tasks/{task_id}", "tasks_item", task_id)

    # ------------------------------------------------------------------ flow API: POST
    async def post_handler(request: Request) -> Response:
        service = DeviceService(runtime, request.url.path)
        if not service.precheck_post():
            return reply(service)
        if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
            service._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "请求格式必须是 JSON")
            return reply(service)
        try:
            size = int(request.headers.get("content-length", "0"))
            if not 1 <= size <= MAX_BODY:
                raise ValueError
            payload = json.loads(await request.body())
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, OSError):
            service._error(HTTPStatus.BAD_REQUEST, "无法读取操作请求")
            return reply(service)
        await run_in_threadpool(service.post, payload)
        return reply(service)

    for paths, tag in ((ROBOT_POST, "robot"), (AGV_POST, "agv"), (QUEUE_POST, "tasks"), ({PREVIEW_STATE}, "preview")):
        for path in sorted(paths):
            model, success = POST_MODELS[path]
            app.router.add_api_route(
                path,
                post_handler,
                callbacks=callbacks(TASK_SUBMISSIONS[path]) if path in TASK_SUBMISSIONS else None,
                methods=["POST"],
                tags=[tag],
                summary=POST_SUMMARIES.get(path, f"POST {path}"),
                response_class=Response,
                status_code=success,
                openapi_extra={"requestBody": request_body(model)},
            )

    # ------------------------------------------------------------------ human preview
    for route, filename, media_type in (
        ("/preview", "preview.html", "text/html; charset=utf-8"),
        ("/preview.css", "preview.css", "text/css; charset=utf-8"),
        ("/preview.js", "preview.js", "text/javascript; charset=utf-8"),
    ):

        def _asset(filename: str = filename, media_type: str = media_type) -> FileResponse:
            return FileResponse(Path(STATIC) / filename, media_type=media_type, headers={"Cache-Control": "no-store"})

        app.add_api_route(route, _asset, methods=["GET"], include_in_schema=False)

    @app.get("/preview/api/cameras", include_in_schema=False)
    def preview_cameras(rescan: int = 0) -> dict:
        return {"cameras": hub().rescan() if rescan else hub().list_cameras()}

    @app.post("/preview/api/cameras/{camera_id}/streams/{kind}/mode", include_in_schema=False)
    def preview_mode(camera_id: str, kind: Kind, body: ModeRequest) -> dict:
        return {"ok": True, "stream": hub().set_mode(camera_id, kind, body.width, body.height, body.fps)}

    @app.post("/preview/api/cameras/{camera_id}/alias", include_in_schema=False)
    def preview_alias(camera_id: str, body: AliasRequest) -> dict:
        return {"ok": True, **hub().set_alias(camera_id, body.name)}

    @app.get("/preview/stream/{camera_id}/{kind}", include_in_schema=False)
    def preview_stream(camera_id: str, kind: Kind) -> StreamingResponse:
        _, gate_stop = runtime.preview_gate.open_viewer()  # 503 while the preview switch is off
        try:
            return stream_response(
                camera_id, kind, clean=False, gate_stop=gate_stop, after=runtime.preview_gate.close_viewer
            )
        except Exception:
            runtime.preview_gate.close_viewer()
            raise

    @app.get("/preview/snapshot/{camera_id}/{kind}", include_in_schema=False, response_class=Response)
    def preview_snapshot(camera_id: str, kind: Kind) -> Response:
        _, _gate_stop = runtime.preview_gate.open_viewer()
        try:
            jpeg, timestamp = hub().capture_photo(camera_id, kind, clean=False)
        finally:
            runtime.preview_gate.close_viewer()
        return Response(
            jpeg, media_type="image/jpeg", headers={"X-Timestamp-Ms": str(timestamp), "Cache-Control": "no-store"}
        )

    # ------------------------------------------------------------------ pages and fallbacks
    def page(path: str) -> Response:
        managed = runtime.workflow is not None
        if path == "/" and managed:
            return call(path, "health")
        assets = TASK_ASSETS if managed else ASSETS
        if path in assets:
            filename, media_type = assets[path]
            if path == "/tasks":
                from .e350.routes import render_panel

                return render_panel(STATIC / filename)
            return Response((STATIC / filename).read_bytes(), media_type=media_type)
        return call(path, "not_found")

    for page_path in ("/", "/tasks", "/styles.css", "/app.js", "/tasks.css", "/tasks.js", "/e350.js"):

        def _page(path: str = page_path) -> Response:
            return page(path)

        app.add_api_route(page_path, _page, methods=["GET"], include_in_schema=False, response_class=Response)

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=HTTPStatus.NO_CONTENT)

    @app.api_route("/{full_path:path}", methods=["GET", "POST"], include_in_schema=False)
    def unknown(request: Request, full_path: str) -> Response:
        service = DeviceService(runtime, request.url.path)
        service.not_found("接口不存在" if request.method == "POST" else "页面不存在")
        return reply(service)

    return app


__all__ = ["create_fastapi_app"]
