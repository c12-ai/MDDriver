"""FastAPI front end on the MDDriver port.

* /api/v1/*  - the model-facing API: camera photos and streams, timestamped frame bundles, and
               vision tasks that the model answers with a decision.
* /preview*  - the human viewing page and its streams, behind the preview switch on /tasks.
* anything else (the /tasks page and the existing /api/* flow API) is forwarded unchanged to the
  in-process MDDriver HTTP server, so both share one robot session, one AGV session and one queue.
"""

from __future__ import annotations

import http.client
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from threading import Event, Thread
from time import sleep
from typing import Literal

from fastapi import FastAPI, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from .cameras import CameraError, CameraHub
from .task_queue import QueueConflict
from .vision import CaptureStore, VisionError
from .web import STATIC, WebServer

LEGACY_TIMEOUT = 30.0
LEGACY_POST_TIMEOUT = 700.0  # direct program starts may wait for IDLE and AGV arrival
PASS_HEADERS = ("content-type", "cache-control", "content-security-policy", "x-content-type-options")
Kind = Literal["rgb", "depth", "ir"]
DecisionAction = Literal[
    "pass", "retry_power", "retry_capture", "retry_button", "stage_error", "fail", "abort",
    "retry_action", "reshoot", "handover",
]
VisionStage = Literal[
    "queued", "starting", "waiting_capture_trigger", "capturing", "awaiting_receipt", "awaiting_decision",
    "retrying", "completed", "failed", "unknown", "cancelled",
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
    max_attempts: int | None = Field(None, ge=1, le=10)
    force_calibration: StrictBool | None = Field(
        None, description="Force BitIn12=True (force-control calibration) even if already calibrated at LM1."
    )
    max_reshoots: int | None = Field(None, ge=0, le=10, description="Re-shots at the same pose when the photo was not received.")
    decision_timeout_sec: float | None = Field(None, ge=1, le=600)
    trigger_timeout_sec: float | None = Field(None, ge=5, le=600)
    duration_sec: float | None = Field(None, ge=0.2, le=10)
    pre_roll_sec: float | None = Field(None, ge=0, le=3)
    max_frames: int | None = Field(None, ge=1, le=300)
    pulse_seconds: float | None = Field(None, ge=0.05, le=5)
    power_int2: int | None = Field(None, description="Plan 2 argument when retrying power: 1 on (default), 0 off.")


class AckRequest(Strict):
    """Did the requester receive the photo? received=false makes the service shoot again at the same pose."""

    capture_seq: int
    received: bool
    reason: str | None = Field(None, max_length=500)


class DecisionRequest(Strict):
    """The model's verdict for one capture.

    pass: accepted (power on/off pressed, button pressed, stage placed correctly); the plan ends, BitIn20.
    retry_power (alias retry_action): plan 12 / int3=1, button not pressed: end the plan, recalibrate force
    control and run power again. retry_button (alias retry_action): plan 11, button not pressed: BitIn21, the
    robot presses again without ending the plan. stage_error (alias handover): plan 12 / int3=2, the stage is
    misplaced: the plan ends normally (BitIn20) and the model arranges the next tasks.
    retry_capture (alias reshoot): shoot again at the same pose. fail / abort: stop with an error.
    """

    capture_seq: int
    action: DecisionAction
    param: int | None = None
    reason: str | None = Field(None, max_length=500)


class PreviewRequest(Strict):
    enabled: bool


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


def _multipart(timestamp_ms: int, jpeg: bytes) -> bytes:
    head = f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\nX-Timestamp-Ms: {timestamp_ms}\r\n\r\n"
    return head.encode("ascii") + jpeg + b"\r\n"


def create_fastapi_app(web: WebServer, backend_port: int) -> FastAPI:
    shutdown = Event()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        shutdown.set()  # ends open streams so the server can exit

    app = FastAPI(title="MDDriver", version="1.0", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                       expose_headers=["X-Timestamp-Ms", "X-Capture-Id", "X-Frame-Count", "X-Camera",
                                       "X-Capture-Ts-Ms", "X-Button-Pressed-Ts-Ms"])
    fallback_store = CaptureStore()

    def hub() -> CameraHub:
        if web.camera_hub is None:
            raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, "未配置相机服务")
        return web.camera_hub

    def store() -> CaptureStore:
        return web.vision.captures if web.vision is not None else fallback_store

    @app.exception_handler(CameraError)
    async def camera_error(_: Request, exc: CameraError) -> JSONResponse:
        return JSONResponse({"ok": False, "error": exc.message}, status_code=exc.status)

    @app.exception_handler(VisionError)
    async def vision_error(_: Request, exc: VisionError) -> JSONResponse:
        return JSONResponse({"ok": False, "error": exc.message}, status_code=exc.status)

    async def mjpeg(frames: Iterator[tuple[int, bytes]], stop: Event, after: object = None) -> AsyncIterator[bytes]:
        try:
            while not shutdown.is_set():
                item = await run_in_threadpool(next, frames, None)
                if item is None:
                    break
                yield _multipart(*item)
        finally:
            stop.set()  # the camera loop ends within half a second and releases the camera
            Thread(target=_close_frames, args=(frames,), daemon=True).start()
            if callable(after):
                after()

    def stream_response(ident: str, kind: str, *, clean: bool, gate_stop=None, after=None) -> StreamingResponse:
        stop = Event()
        frames = hub().stream_frames(
            ident, kind, clean=clean,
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
            jpeg, media_type="image/jpeg",
            headers={"X-Timestamp-Ms": str(timestamp), "X-Camera": hub().name_of(camera_id), "Cache-Control": "no-store"},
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
            camera_id, body.kind, duration_sec=body.duration_sec, pre_roll_sec=body.pre_roll_sec,
            max_frames=body.max_frames,
        )
        capture_id = store().put(zip_bytes, photo_jpeg, manifest)
        return Response(
            zip_bytes, media_type="application/zip",
            headers={"X-Capture-Id": capture_id, "X-Frame-Count": str(manifest["frame_count"]),
                     "Content-Disposition": f'attachment; filename="{manifest["camera"]}_{manifest["trigger_ts_ms"]}.zip"'},
        )

    # ------------------------------------------------------------------ model API: vision tasks
    def queue():
        if web.task_queue is None or web.vision is None:
            raise VisionError(HTTPStatus.SERVICE_UNAVAILABLE, "未启用流程 API")
        return web.task_queue

    @app.post("/api/v1/vision-tasks", status_code=202, tags=["vision"])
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
        return {"task_id": task.id, "status_url": f"/api/v1/vision-tasks/{task.id}", "task": task.view()}

    @app.get("/api/v1/vision-tasks/{task_id}", tags=["vision"])
    def vision_task(
        task_id: str,
        wait_state: VisionStage | None = None,
        timeout: float = Query(0, ge=0, le=60),
    ) -> dict:
        """Task state. With wait_state, long-poll up to `timeout` seconds until that stage (or the end)."""
        vision = queue() and web.vision
        assert vision is not None
        view = vision.wait_for_stage(task_id, wait_state, timeout) if wait_state else vision.view(task_id)
        if view is None:
            raise VisionError(HTTPStatus.NOT_FOUND, "视觉任务不存在或已超出保留范围")
        queued = web.task_queue.task_view(task_id) if web.task_queue is not None else None
        return {**view, "task": queued["task"] if queued else None}

    @app.post("/api/v1/vision-tasks/{task_id}/ack", tags=["vision"])
    def vision_ack(task_id: str, body: AckRequest) -> dict:
        """Confirm the photo arrived (received=true -> awaiting_decision) or ask for a re-shoot (false)."""
        vision = queue() and web.vision
        assert vision is not None
        return {"ok": True, **vision.ack_receipt(task_id, body.capture_seq, body.received, body.reason)}

    @app.post("/api/v1/vision-tasks/{task_id}/decision", tags=["vision"])
    def vision_decision(task_id: str, body: DecisionRequest) -> dict:
        vision = queue() and web.vision
        assert vision is not None
        decision = vision.submit_decision(task_id, body.capture_seq, body.action, body.param, body.reason)
        return {"ok": True, "decision": decision}

    def _capture_headers(record) -> dict[str, str]:
        manifest = record.manifest
        headers = {}
        if manifest.get("capture_ts_ms") is not None:
            headers["X-Capture-Ts-Ms"] = str(manifest["capture_ts_ms"])
        if manifest.get("button_pressed_ts_ms") is not None:
            headers["X-Button-Pressed-Ts-Ms"] = str(manifest["button_pressed_ts_ms"])
        return headers

    @app.get("/api/v1/captures/{capture_id}", tags=["vision"], response_class=Response)
    def capture_zip(capture_id: str) -> Response:
        record = _capture(capture_id)
        return Response(record.zip_bytes, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{capture_id}.zip"',
                                 **_capture_headers(record)})

    @app.get("/api/v1/captures/{capture_id}/manifest", tags=["vision"])
    def capture_manifest(capture_id: str) -> dict:
        return _capture(capture_id).manifest

    @app.get("/api/v1/captures/{capture_id}/photo", tags=["vision"], response_class=Response)
    def capture_photo(capture_id: str) -> Response:
        return Response(_capture(capture_id).photo, media_type="image/jpeg", headers=_capture_headers(_capture(capture_id)))

    def _capture(capture_id: str):
        record = store().get(capture_id)
        if record is None:
            raise VisionError(HTTPStatus.NOT_FOUND, "抓拍不存在或已超出保留范围")
        return record

    # ------------------------------------------------------------------ human preview
    @app.get("/api/preview/state", tags=["preview"])
    def preview_state() -> dict:
        return {"ok": True, **web.preview_gate.state(web.camera_hub)}

    @app.post("/api/preview/state", tags=["preview"])
    def set_preview_state(body: PreviewRequest) -> dict:
        web.preview_gate.set_enabled(body.enabled)
        return {"ok": True, **web.preview_gate.state(web.camera_hub)}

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
        _, gate_stop = web.preview_gate.open_viewer()  # 503 while the preview switch is off
        try:
            return stream_response(
                camera_id, kind, clean=False, gate_stop=gate_stop, after=web.preview_gate.close_viewer
            )
        except Exception:
            web.preview_gate.close_viewer()
            raise

    @app.get("/preview/snapshot/{camera_id}/{kind}", include_in_schema=False, response_class=Response)
    def preview_snapshot(camera_id: str, kind: Kind) -> Response:
        _, _gate_stop = web.preview_gate.open_viewer()
        try:
            jpeg, timestamp = hub().capture_photo(camera_id, kind, clean=False)
        finally:
            web.preview_gate.close_viewer()
        return Response(jpeg, media_type="image/jpeg", headers={"X-Timestamp-Ms": str(timestamp), "Cache-Control": "no-store"})

    # ------------------------------------------------------------------ legacy MDDriver API
    def forward(method: str, target: str, body: bytes | None, content_type: str | None) -> tuple[int, dict, bytes]:
        timeout = LEGACY_POST_TIMEOUT if method == "POST" else LEGACY_TIMEOUT
        connection = http.client.HTTPConnection("127.0.0.1", backend_port, timeout=timeout)
        try:
            headers = {"Content-Type": content_type} if content_type else {}
            connection.request(method, target, body, headers)  # no Origin: managed mode accepts programmatic clients
            reply = connection.getresponse()
            data = reply.read()
            return reply.status, {k: v for k, v in reply.getheaders() if k.lower() in PASS_HEADERS}, data
        finally:
            connection.close()

    @app.api_route("/{full_path:path}", methods=["GET", "POST"], include_in_schema=False)
    async def legacy(request: Request, full_path: str) -> Response:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        body = await request.body() if request.method == "POST" else None
        try:
            status, headers, data = await run_in_threadpool(
                forward, request.method, target, body, request.headers.get("content-type")
            )
        except OSError as exc:
            return JSONResponse({"ok": False, "message": f"MDDriver 内部服务不可用：{exc}"}, status_code=502)
        return Response(data, status_code=status, headers=headers)

    return app


__all__ = ["create_fastapi_app"]
