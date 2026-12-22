"""SN-keyed Orbbec camera hub for the Orin: live frames, timestamped bursts and a human-preview gate.

Cameras are identified by USB serial number and mapped to stable role names (Head / left / right) in
cameras.json, so swapping cables or ports never changes which camera is which. OpenCV and NumPy are
imported lazily, so the rest of MDDriver (and its tests) run without them.
"""

from __future__ import annotations

import contextlib
import glob
import io
import json
import logging
import os
import re
import subprocess
import tempfile
import zipfile
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from threading import Condition, Event, RLock, Thread, current_thread
from time import monotonic, time
from typing import Any, Protocol

LOG = logging.getLogger(__name__)
ORBBEC_VENDOR_ID = "2bc5"
JPEG_QUALITY = 80
CLEAN_JPEG_QUALITY = 90
IDLE_STOP_SECONDS = 3.0
KINDS = ("rgb", "depth", "ir")
DEFAULT_MODE = {"rgb": (640, 480, 15), "depth": (640, 400, 15), "ir": (640, 400, 15)}
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
FORMAT_RE = re.compile(r"\[\d+\]:\s*'([^']{4})'")
SIZE_RE = re.compile(r"Size:\s*Discrete\s+(\d+)x(\d+)")
IVAL_RE = re.compile(r"Interval:\s*Discrete\s+[\d.]+s\s+\(([\d.]+)\s+fps\)")

Mode = tuple[int, int, int]  # (width, height, fps)


def _cv2() -> Any:
    import cv2

    return cv2


def _np() -> Any:
    import numpy

    return numpy


class CameraError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message


@dataclass(frozen=True)
class StreamSpec:
    kind: str  # "rgb", "depth", "ir"
    device: str
    backend: str  # "opencv_rgb", "opencv_y16", "opencv_grey", "v4l2_z16"
    fourcc: str
    width: int
    height: int
    fps: int
    interface: str
    modes: tuple[Mode, ...] = ()


@dataclass(frozen=True)
class CameraInfo:
    serial: str
    product: str
    usb_path: str
    speed_mbps: int
    streams: dict[str, StreamSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class Frame:
    seq: int
    ts_ms: int
    bgr: Any
    hud: str
    fps: float
    clean_jpeg: bytes | None = None


class CameraHubProtocol(Protocol):
    """What the service needs from a camera hub (CameraHub, or a test double)."""

    def resolve(self, ident: str) -> str | None: ...
    def name_of(self, ident: str) -> str: ...
    def list_cameras(self) -> list[dict[str, Any]]: ...
    def rescan(self) -> list[dict[str, Any]]: ...
    def online_count(self) -> int: ...
    def set_mode(self, ident: str, kind: str, width: int, height: int, fps: int) -> dict[str, Any]: ...
    def set_alias(self, ident: str, name: str) -> dict[str, Any]: ...
    def capture_photo(
        self, ident: str, kind: str = "rgb", *, clean: bool = True, timeout: float = 8.0
    ) -> tuple[bytes, int]: ...
    def stream_frames(
        self, ident: str, kind: str = "rgb", *, clean: bool = True, should_stop: Callable[[], bool] = ...
    ) -> Iterator[tuple[int, bytes]]: ...
    def begin_watch(self, pre_roll_sec: float = 0.5, kind: str = "rgb") -> None: ...
    def end_watch(self) -> None: ...
    def capture_burst_zip(
        self,
        ident: str,
        kind: str = "rgb",
        *,
        duration_sec: float = 2.5,
        pre_roll_sec: float = 0.5,
        max_frames: int = 120,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[bytes, bytes, dict[str, Any]]: ...
    def close(self) -> None: ...


# --------------------------------------------------------------------------- discovery


def _read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _list_v4l2_formats_ext(device: str) -> dict[str, list[Mode]]:
    """Return {fourcc: [(w, h, fps), ...]} for a V4L2 capture node (empty for metadata nodes)."""
    try:
        res = subprocess.run(
            ["v4l2-ctl", "-d", device, "--list-formats-ext"], capture_output=True, text=True, timeout=5, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return {}

    result: dict[str, list[Mode]] = {}
    fmt: str | None = None
    size: tuple[int, int] | None = None
    for line in res.stdout.splitlines():
        match = FORMAT_RE.search(line)
        if match:
            fmt = match.group(1)
            result.setdefault(fmt, [])
            size = None
            continue
        match = SIZE_RE.search(line)
        if match and fmt is not None:
            size = (int(match.group(1)), int(match.group(2)))
            continue
        match = IVAL_RE.search(line)
        if match and fmt is not None and size is not None:
            mode = (size[0], size[1], round(float(match.group(1))))
            if mode not in result[fmt]:
                result[fmt].append(mode)
    return {k: sorted(v, key=lambda m: (m[0] * m[1], m[0], -m[2])) for k, v in result.items() if v}


def pick_mode(modes: tuple[Mode, ...] | list[Mode], wanted: Mode) -> Mode:
    if wanted in modes:
        return wanted
    area = wanted[0] * wanted[1]
    return min(modes, key=lambda m: (abs(m[0] * m[1] - area), abs(m[2] - wanted[2])))


def group_modes(modes: tuple[Mode, ...]) -> list[dict[str, Any]]:
    grouped: dict[tuple[int, int], list[int]] = {}
    for width, height, fps in modes:
        grouped.setdefault((width, height), []).append(fps)
    return [
        {"width": w, "height": h, "fps": sorted(set(rates), reverse=True)}
        for (w, h), rates in sorted(grouped.items(), key=lambda item: (item[0][0] * item[0][1], item[0][0]))
    ]


def _make_spec(
    kind: str, device: str, backend: str, fourcc: str, interface: str, formats: dict[str, list[Mode]]
) -> StreamSpec | None:
    modes = tuple(formats.get(fourcc, ()))
    if not modes:
        return None
    width, height, fps = pick_mode(modes, DEFAULT_MODE[kind])
    return StreamSpec(kind, device, backend, fourcc, width, height, fps, interface, modes)


def discover_orbbec_cameras() -> list[CameraInfo]:
    """Discover connected Orbbec cameras and classify their RGB, depth and IR capture nodes."""
    grouped: dict[str, dict[str, Any]] = {}
    nodes = sorted(
        glob.glob("/dev/video*"),
        key=lambda p: int(p.rsplit("video", 1)[-1]) if p.rsplit("video", 1)[-1].isdigit() else 9999,
    )
    for device in nodes:
        index = device.rsplit("video", 1)[-1]
        if not index.isdigit():
            continue
        sys_dev = os.path.realpath(f"/sys/class/video4linux/video{index}/device")
        if not os.path.isdir(sys_dev):
            continue
        usb_dev = os.path.dirname(sys_dev)
        if _read_text(os.path.join(usb_dev, "idVendor")).lower() != ORBBEC_VENDOR_ID:
            continue
        formats = _list_v4l2_formats_ext(device)
        if not formats:
            continue
        interface = _read_text(os.path.join(sys_dev, "interface"))
        serial = _read_text(os.path.join(usb_dev, "serial")) or os.path.basename(usb_dev)
        speed_text = _read_text(os.path.join(usb_dev, "speed"))
        try:
            speed = int(float(speed_text)) if speed_text else 0
        except ValueError:
            speed = 0
        camera = grouped.setdefault(
            serial,
            {
                "serial": serial,
                "product": _read_text(os.path.join(usb_dev, "product")) or "Orbbec Camera",
                "usb_path": os.path.basename(usb_dev),
                "speed_mbps": speed,
                "nodes": [],
            },
        )
        camera["nodes"].append((device, interface, formats))

    cameras: list[CameraInfo] = []
    for serial, info in sorted(grouped.items()):
        streams: dict[str, StreamSpec] = {}
        assigned: set[str] = set()
        # Pass 1: RGB and depth, so depth nodes are never taken for IR.
        for device, interface, formats in info["nodes"]:
            if "rgb" not in streams and (
                "RGB" in interface
                or (
                    ("MJPG" in formats or "YUYV" in formats)
                    and "Z16 " not in formats
                    and "Y16 " not in formats
                    and "GREY" not in formats
                )
            ):
                fourcc = "MJPG" if "MJPG" in formats else "YUYV"
                spec = _make_spec("rgb", device, "opencv_rgb", fourcc, interface, formats)
                if spec is not None:
                    streams["rgb"] = spec
                    assigned.add(device)
                    continue
            if "depth" not in streams:
                spec = None
                if "Z16 " in formats:
                    spec = _make_spec("depth", device, "v4l2_z16", "Z16 ", interface, formats)
                elif "Depth" in interface and "Y16 " in formats:
                    spec = _make_spec("depth", device, "opencv_y16", "Y16 ", interface, formats)
                if spec is not None:
                    streams["depth"] = spec
                    assigned.add(device)
        # Pass 2: IR is a GREY node that depth did not take; Bayer-only nodes are skipped.
        for device, interface, formats in info["nodes"]:
            if device in assigned or "ir" in streams or "GREY" not in formats:
                continue
            spec = _make_spec("ir", device, "opencv_grey", "GREY", interface, formats)
            if spec is not None:
                streams["ir"] = spec
                assigned.add(device)
        cameras.append(CameraInfo(serial, info["product"], info["usb_path"], info["speed_mbps"], streams))
    return cameras


# --------------------------------------------------------------------------- rendering


def _draw_overlay(bgr: Any, text: str) -> Any:
    cv2 = _cv2()
    cv2.rectangle(bgr, (6, 6), (min(bgr.shape[1] - 6, 14 + len(text) * 8), 30), (15, 18, 24), -1)
    cv2.putText(bgr, text, (10, 23), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (235, 242, 250), 1, cv2.LINE_AA)
    return bgr


def _render_rgb(frame: Any) -> tuple[Any, str]:
    cv2 = _cv2()
    if frame.ndim == 2:
        bgr = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    elif frame.shape[2] == 4:
        bgr = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
    else:
        bgr = frame
    return bgr, f"RGB {bgr.shape[1]}x{bgr.shape[0]}"


def _render_depth(raw: Any) -> tuple[Any, str]:
    cv2, np = _cv2(), _np()
    if raw.ndim == 3 and raw.shape[2] == 1:
        raw = raw[:, :, 0]
    raw16 = raw.astype(np.uint16, copy=False)
    valid = raw16 > 0
    if np.any(valid):
        values = raw16[valid]
        low = float(np.percentile(values, 2))
        high = float(np.percentile(values, 98))
        if high <= low:
            high = low + 1.0
        norm = np.clip((raw16.astype(np.float32) - low) / (high - low), 0.0, 1.0)
        bgr = cv2.applyColorMap((norm * 255.0).astype(np.uint8), cv2.COLORMAP_TURBO)
        bgr[~valid] = 0
    else:
        bgr = np.zeros((raw16.shape[0], raw16.shape[1], 3), dtype=np.uint8)
    cy, cx = raw16.shape[0] // 2, raw16.shape[1] // 2
    cv2.drawMarker(bgr, (cx, cy), (255, 255, 255), cv2.MARKER_CROSS, 14, 1, cv2.LINE_AA)
    return bgr, f"DEPTH {raw16.shape[1]}x{raw16.shape[0]} | c={int(raw16[cy, cx])}"


def _render_ir(raw: Any) -> tuple[Any, str]:
    cv2, np = _cv2(), _np()
    gray = (raw[:, :, 0] if raw.ndim == 3 else raw).astype(np.uint8, copy=False)
    gain = min(8.0, 220.0 / max(float(np.percentile(gray, 99)), 1.0))
    scaled = np.clip(gray.astype(np.float32) * gain, 0, 255).astype(np.uint8)
    return cv2.cvtColor(scaled, cv2.COLOR_GRAY2BGR), f"IR {gray.shape[1]}x{gray.shape[0]} | {gain:.1f}x"


def _read_exact(stream: Any, size: int) -> bytes | None:
    chunks: list[bytes] = []
    while size > 0:
        chunk = stream.read(size)
        if not chunk:
            return None
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _encode_jpeg(bgr: Any, quality: int) -> bytes | None:
    cv2 = _cv2()
    ok, encoded = cv2.imencode(".jpg", bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return encoded.tobytes() if ok else None


def encode_frame(frame: Frame, clean: bool) -> bytes:
    """JPEG for one frame: the clean image, or a copy with the status overlay for human viewers."""
    if clean:
        jpeg = frame.clean_jpeg if frame.clean_jpeg is not None else _encode_jpeg(frame.bgr, CLEAN_JPEG_QUALITY)
    else:
        jpeg = _encode_jpeg(_draw_overlay(frame.bgr.copy(), f"{frame.hud} | {frame.fps:.1f} fps"), JPEG_QUALITY)
    if jpeg is None:
        raise CameraError(HTTPStatus.INTERNAL_SERVER_ERROR, "JPEG 编码失败")
    return jpeg


# --------------------------------------------------------------------------- stream worker


class StreamWorker:
    """Lazy, reference-counted capture worker for one camera stream."""

    def __init__(self, serial: str, spec: StreamSpec) -> None:
        self.serial = serial
        self.spec = spec
        self._cond = Condition()
        self._clients = 0
        self._last_activity = 0.0
        self._thread: Thread | None = None
        self._stop_event = Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._latest: Frame | None = None
        self._seq = 0
        self._fps = 0.0
        self._error: str | None = None
        self._running = False
        self._ring: deque[tuple[int, int, bytes, int, int]] | None = None
        self._ring_seconds = 0.0
        self.ir_startup_depth: StreamWorker | None = None

    def status(self) -> dict[str, Any]:
        with self._cond:
            spec = self.spec
            return {
                "kind": spec.kind,
                "device": spec.device,
                "backend": spec.backend,
                "fourcc": spec.fourcc.strip(),
                "width": spec.width,
                "height": spec.height,
                "target_fps": spec.fps,
                "supported_modes": group_modes(spec.modes),
                "running": self._running,
                "clients": self._clients,
                "fps": round(self._fps, 1),
                "error": self._error,
            }

    def is_running(self) -> bool:
        with self._cond:
            return self._running

    def current_seq(self) -> int:
        with self._cond:
            return self._seq

    def set_ring(self, seconds: float) -> None:
        """Keep the last `seconds` of clean JPEG frames (0 disables) for pre-roll in bursts."""
        with self._cond:
            self._ring_seconds = max(0.0, seconds)
            self._resize_ring_locked()

    def _resize_ring_locked(self) -> None:
        if self._ring_seconds <= 0:
            self._ring = None
        else:
            size = max(8, int(self._ring_seconds * self.spec.fps) + 8)
            self._ring = deque(self._ring or (), maxlen=size)

    def ring_snapshot(self) -> list[tuple[int, int, bytes, int, int]]:
        with self._cond:
            return list(self._ring or ())

    # ---- lifecycle (*_locked callers hold self._cond)
    def _start_locked(self) -> None:
        self._last_activity = monotonic()
        if self._running:
            return
        previous = self._thread
        event = Event()
        self._stop_event = event
        self._error = None
        self._running = True
        thread = Thread(
            target=self._run, args=(event, previous, self.spec), name=f"cam-{self.serial}-{self.spec.kind}", daemon=True
        )
        self._thread = thread
        thread.start()

    def acquire_client(self) -> None:
        with self._cond:
            self._clients += 1
            self._start_locked()

    def release_client(self) -> None:
        with self._cond:
            self._clients = max(0, self._clients - 1)
            self._last_activity = monotonic()

    def stop(self) -> None:
        with self._cond:
            event, proc, thread = self._stop_event, self._proc, self._thread
            self._running = False
            event.set()
            self._cond.notify_all()
        self._teardown(proc, thread)

    def reconfigure(self, width: int, height: int, fps: int) -> None:
        with self._cond:
            event, proc, thread = self._stop_event, self._proc, self._thread
            self.spec = replace(self.spec, width=width, height=height, fps=fps)
            self._latest = None
            self._ring = deque(maxlen=self._ring.maxlen) if self._ring is not None else None
            self._resize_ring_locked()
            self._error = None
            self._fps = 0.0
            self._running = False
            event.set()
            self._cond.notify_all()
        self._teardown(proc, thread)

    @staticmethod
    def _teardown(proc: subprocess.Popen[bytes] | None, thread: Thread | None) -> None:
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
        if thread is not None and thread.is_alive() and thread is not current_thread():
            thread.join(timeout=5.0)

    # ---- consumers
    def wait_next_frame(self, last_seq: int, timeout: float = 5.0) -> Frame | None:
        deadline = monotonic() + timeout
        with self._cond:
            while self._seq <= last_seq and self._running:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            if self._seq <= last_seq:
                return None
            return self._latest

    def fresh_frame(self, timeout: float = 8.0) -> Frame:
        """The first frame published after this call (starts the camera if needed)."""
        called_ms = int(time() * 1000)
        deadline = monotonic() + timeout
        self.acquire_client()
        try:
            last_seq = self.current_seq()
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                frame = self.wait_next_frame(last_seq, timeout=min(remaining, 1.0))
                if frame is not None:
                    last_seq = frame.seq
                    if frame.ts_ms >= called_ms:
                        return frame
                elif not self.is_running():
                    break
            raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, self.status()["error"] or "等待相机画面超时")
        finally:
            self.release_client()

    # ---- capture thread
    def _should_stop(self, event: Event) -> bool:
        with self._cond:
            if event.is_set():
                return True
            if self._clients == 0 and monotonic() - self._last_activity >= IDLE_STOP_SECONDS:
                if self._thread is current_thread():
                    self._running = False
                return True
            return False

    def _publish(self, event: Event, bgr: Any, hud: str, fps: float) -> None:
        ring_jpeg = _encode_jpeg(bgr, CLEAN_JPEG_QUALITY) if self._ring is not None else None
        ts_ms = int(time() * 1000)
        with self._cond:
            if event.is_set():
                return
            self._seq += 1
            frame = Frame(self._seq, ts_ms, bgr, hud, fps, ring_jpeg)
            self._latest = frame
            if ring_jpeg is not None and self._ring is not None:
                self._ring.append((frame.seq, ts_ms, ring_jpeg, bgr.shape[1], bgr.shape[0]))
            self._fps = fps
            self._error = None
            self._cond.notify_all()

    def _set_error(self, event: Event, message: str) -> None:
        with self._cond:
            if not event.is_set():
                self._error = message
            self._cond.notify_all()

    def _run(self, event: Event, previous: Thread | None, spec: StreamSpec) -> None:
        try:
            if previous is not None and previous.is_alive():
                previous.join(timeout=5.0)
            if event.is_set():
                return
            if spec.backend == "v4l2_z16":
                self._run_v4l2_z16(event, spec)
            else:
                self._run_opencv(event, spec)
        except Exception as exc:
            LOG.warning("相机 %s/%s 采集异常：%s", self.serial, spec.kind, exc)
            self._set_error(event, f"{type(exc).__name__}: {exc}")
        finally:
            with self._cond:
                if self._thread is current_thread():
                    self._running = False
                    self._fps = 0.0
                self._cond.notify_all()

    @staticmethod
    def _open_opencv(spec: StreamSpec) -> Any:
        cv2 = _cv2()
        cap = cv2.VideoCapture(spec.device, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            raise OSError(f"Failed to open {spec.device}")
        try:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*spec.fourcc))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, spec.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, spec.height)
            cap.set(cv2.CAP_PROP_FPS, spec.fps)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if spec.backend in ("opencv_y16", "opencv_grey"):
                cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)
            return cap
        except Exception:
            cap.release()
            raise

    def _run_opencv(self, event: Event, spec: StreamSpec) -> None:
        cap = self._open_opencv(spec)
        try:
            fps_ema = 0.0
            previous_ts = monotonic()
            failures = 0
            while not self._should_stop(event):
                ok, frame = cap.read()
                if not ok or frame is None:
                    failures += 1
                    # A Gemini 2 GREY node can stall on cold start while RGB is running.
                    # Warm only its sibling depth stream, then reopen the failed IR node.
                    depth = self.ir_startup_depth
                    if not fps_ema and depth is not None:
                        if self._should_stop(event):
                            return
                        if failures >= 3:
                            self._set_error(event, f"IR startup timed out on {spec.device}")
                            return
                        cap.release()
                        cap = None
                        with contextlib.suppress(CameraError):
                            depth.fresh_frame(timeout=1.0)
                        if self._should_stop(event):
                            return
                        cap = self._open_opencv(spec)
                        previous_ts = monotonic()
                        continue
                    if failures >= 15:
                        self._set_error(event, f"Camera read failed on {spec.device}")
                        break
                    event.wait(0.05)
                    continue
                failures = 0
                now = monotonic()
                instant = 1.0 / max(now - previous_ts, 1e-4)
                previous_ts = now
                fps_ema = instant if fps_ema == 0.0 else 0.8 * fps_ema + 0.2 * instant
                if spec.backend == "opencv_rgb":
                    bgr, hud = _render_rgb(frame)
                elif spec.backend == "opencv_y16":
                    bgr, hud = _render_depth(frame)
                else:
                    bgr, hud = _render_ir(frame)
                self._publish(event, bgr, hud, fps_ema)
        finally:
            if cap is not None:
                cap.release()

    def _run_v4l2_z16(self, event: Event, spec: StreamSpec) -> None:
        np = _np()
        frame_bytes = spec.width * spec.height * 2
        command = [
            "v4l2-ctl",
            "-d",
            spec.device,
            f"--set-fmt-video=width={spec.width},height={spec.height},pixelformat=Z16 ",
            f"--set-parm={spec.fps}",
            "--stream-mmap=3",
            "--stream-to=-",
        ]
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=frame_bytes)
        with self._cond:
            self._proc = proc
            if event.is_set():
                proc.terminate()
        try:
            assert proc.stdout is not None
            fps_ema = 0.0
            previous_ts = monotonic()
            while not self._should_stop(event):
                raw = _read_exact(proc.stdout, frame_bytes)
                if raw is None:
                    self._set_error(event, f"v4l2-ctl stream ended on {spec.device}")
                    break
                now = monotonic()
                instant = 1.0 / max(now - previous_ts, 1e-4)
                previous_ts = now
                fps_ema = instant if fps_ema == 0.0 else 0.8 * fps_ema + 0.2 * instant
                bgr, hud = _render_depth(np.frombuffer(raw, dtype=np.uint16).reshape((spec.height, spec.width)))
                self._publish(event, bgr, hud, fps_ema)
        finally:
            with self._cond:
                if self._proc is proc:
                    self._proc = None
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            if proc.stdout is not None:
                proc.stdout.close()


# --------------------------------------------------------------------------- hub


def _same_hardware(a: StreamSpec, b: StreamSpec) -> bool:
    return replace(a, width=0, height=0, fps=0) == replace(b, width=0, height=0, fps=0)


class CameraHub:
    """SN-keyed registry persisted in cameras.json; owns every StreamWorker."""

    def __init__(self, config_path: str | os.PathLike[str] | None = None) -> None:
        self._lock = RLock()
        self._path = os.fspath(config_path) if config_path is not None else None
        self._config = self._load_config()
        self._discovered: dict[str, CameraInfo] = {}
        self._workers: dict[tuple[str, str], StreamWorker] = {}
        self._watching = 0
        self._watch_pre_roll = 0.0
        self._watched: list[StreamWorker] = []
        self.rescan()

    # ---- config persistence
    def _load_config(self) -> dict[str, Any]:
        data: Any = {}
        if self._path is not None:
            try:
                with open(self._path, encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                data = {}
        entries = data.get("cameras") if isinstance(data, dict) else None
        clean: list[dict[str, Any]] = []
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict) and isinstance(entry.get("serial"), str) and entry["serial"]:
                entry.setdefault("name", entry["serial"])
                if not isinstance(entry.get("streams"), dict):
                    entry["streams"] = {}
                clean.append(entry)
        return {"cameras": clean}

    def _save_config(self) -> None:
        if self._path is None:
            return
        directory = os.path.dirname(os.path.abspath(self._path))
        fd, temporary = tempfile.mkstemp(prefix=".cameras.", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._config, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(temporary, self._path)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise

    def _entry(self, serial: str) -> dict[str, Any] | None:
        return next((entry for entry in self._config["cameras"] if entry["serial"] == serial), None)

    # ---- lookup
    def resolve(self, ident: str) -> str | None:
        """Resolve an exact SN or a case-insensitive name to the SN."""
        with self._lock:
            for entry in self._config["cameras"]:
                if entry["serial"] == ident:
                    return entry["serial"]
            lowered = ident.lower()
            for entry in self._config["cameras"]:
                if str(entry.get("name", "")).lower() == lowered:
                    return entry["serial"]
        return None

    def worker(self, ident: str, kind: str) -> StreamWorker:
        serial = self.resolve(ident)
        if serial is None or kind not in KINDS:
            raise CameraError(HTTPStatus.NOT_FOUND, f"相机或画面类型不存在：{ident}/{kind}")
        with self._lock:
            worker = self._workers.get((serial, kind))
        if worker is None:
            raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, f"相机离线或没有该画面：{ident}/{kind}")
        return worker

    def name_of(self, ident: str) -> str:
        serial = self.resolve(ident)
        entry = self._entry(serial) if serial else None
        return str(entry["name"]) if entry else ident

    # ---- discovery
    def rescan(self) -> list[dict[str, Any]]:
        discovered = discover_orbbec_cameras()
        with self._lock:
            changed = False
            for cam in discovered:
                entry: dict[str, Any] | None = self._entry(cam.serial)
                if entry is None:
                    entry = {"serial": cam.serial, "name": cam.serial, "streams": {}}
                    self._config["cameras"].append(entry)
                    changed = True
                for key, value in (
                    ("product", cam.product),
                    ("last_usb_path", cam.usb_path),
                    ("last_speed_mbps", cam.speed_mbps),
                ):
                    if entry.get(key) != value:
                        entry[key] = value
                        changed = True
            old = self._workers
            workers: dict[tuple[str, str], StreamWorker] = {}
            for cam in discovered:
                entry = self._entry(cam.serial) or {}
                for kind, spec in cam.streams.items():
                    pref = (entry.get("streams") or {}).get(kind) or {}
                    wanted = (pref.get("width"), pref.get("height"), pref.get("fps"))
                    if wanted in spec.modes:
                        spec = replace(spec, width=wanted[0], height=wanted[1], fps=wanted[2])
                    existing = old.get((cam.serial, kind))
                    if existing is not None and _same_hardware(existing.spec, spec):
                        workers[(cam.serial, kind)] = existing
                    else:
                        workers[(cam.serial, kind)] = StreamWorker(cam.serial, spec)
                ir = workers.get((cam.serial, "ir"))
                depth = workers.get((cam.serial, "depth"))
                if ir is not None:
                    ir.ir_startup_depth = depth if depth and depth.spec.backend == "opencv_y16" else None
            removed = [w for key, w in old.items() if workers.get(key) is not w]
            self._discovered = {cam.serial: cam for cam in discovered}
            self._workers = workers
            if changed:
                self._save_config()
        for worker in removed:
            worker.stop()
        return self.list_cameras()

    def list_cameras(self) -> list[dict[str, Any]]:
        with self._lock:
            cameras: list[dict[str, Any]] = []
            for entry in self._config["cameras"]:
                serial = entry["serial"]
                name = entry.get("name", serial)
                cam = self._discovered.get(serial)
                streams: dict[str, Any] = {}
                for kind in KINDS:
                    worker = self._workers.get((serial, kind))
                    if worker is not None:
                        streams[kind] = worker.status()
                cameras.append(
                    {
                        "name": name,
                        "serial": serial,
                        "online": cam is not None,
                        "product": cam.product if cam else entry.get("product", ""),
                        "usb_path": cam.usb_path if cam else entry.get("last_usb_path", ""),
                        "speed_mbps": cam.speed_mbps if cam else entry.get("last_speed_mbps", 0),
                        "streams": streams,
                    }
                )
            return cameras

    def online_count(self) -> int:
        with self._lock:
            return len(self._discovered)

    # ---- mutations
    def set_mode(self, ident: str, kind: str, width: int, height: int, fps: int) -> dict[str, Any]:
        worker = self.worker(ident, kind)
        if (width, height, fps) not in worker.spec.modes:
            raise CameraError(HTTPStatus.BAD_REQUEST, f"不支持的模式 {width}x{height}@{fps}：{ident}/{kind}")
        worker.reconfigure(width, height, fps)
        with self._lock:
            entry = self._entry(worker.serial)
            if entry is not None:
                entry.setdefault("streams", {})[kind] = {"width": width, "height": height, "fps": fps}
                self._save_config()
        return worker.status()

    def set_alias(self, ident: str, name: str) -> dict[str, Any]:
        name = name.strip()
        if not NAME_RE.match(name):
            raise CameraError(HTTPStatus.BAD_REQUEST, "名称只能含字母、数字和 _.-，最长 32 位")
        serial = self.resolve(ident)
        if serial is None:
            raise CameraError(HTTPStatus.NOT_FOUND, f"相机不存在：{ident}")
        with self._lock:
            for entry in self._config["cameras"]:
                if entry["serial"] != serial and (
                    entry["serial"] == name or str(entry.get("name", "")).lower() == name.lower()
                ):
                    raise CameraError(HTTPStatus.BAD_REQUEST, f"名称已被使用：{name}")
            entry = self._entry(serial)
            assert entry is not None
            entry["name"] = name
            self._save_config()
        return {"serial": serial, "name": name}

    # ---- frames
    def capture_photo(
        self, ident: str, kind: str = "rgb", *, clean: bool = True, timeout: float = 8.0
    ) -> tuple[bytes, int]:
        """One fresh JPEG captured after the call, with its capture time in ms since the epoch."""
        frame = self.worker(ident, kind).fresh_frame(timeout)
        return encode_frame(frame, clean), frame.ts_ms

    def stream_frames(
        self, ident: str, kind: str = "rgb", *, clean: bool = True, should_stop: Callable[[], bool] = lambda: False
    ) -> Iterator[tuple[int, bytes]]:
        """Yield (capture time ms, JPEG) for each new frame until `should_stop` or the camera stops."""
        worker = self.worker(ident, kind)
        worker.acquire_client()
        try:
            last_seq = worker.current_seq()
            while not should_stop():
                frame = worker.wait_next_frame(last_seq, timeout=0.5)
                if frame is None:
                    if not worker.is_running():
                        return
                    continue
                last_seq = frame.seq
                yield frame.ts_ms, encode_frame(frame, clean)
        finally:
            worker.release_client()

    def begin_watch(self, pre_roll_sec: float = 0.5, kind: str = "rgb") -> None:
        """Keep every online camera warm and buffer `pre_roll_sec` so bursts also catch what came just before."""
        with self._lock:
            self._watching += 1
            if self._watching > 1:
                if pre_roll_sec > self._watch_pre_roll:  # nested watches keep the longest pre-roll
                    self._watch_pre_roll = pre_roll_sec
                    for worker in self._watched:
                        worker.set_ring(pre_roll_sec)
                return
            self._watch_pre_roll = pre_roll_sec
            self._watched = [w for (_, k), w in self._workers.items() if k == kind]
        for worker in self._watched:
            worker.set_ring(pre_roll_sec)
            worker.acquire_client()

    def end_watch(self) -> None:
        with self._lock:
            if self._watching == 0:
                return
            self._watching -= 1
            if self._watching > 0:
                return
            watched, self._watched = self._watched, []
            self._watch_pre_roll = 0.0
        for worker in watched:
            worker.set_ring(0)
            worker.release_client()

    def capture_burst_zip(
        self,
        ident: str,
        kind: str = "rgb",
        *,
        duration_sec: float = 2.5,
        pre_roll_sec: float = 0.5,
        max_frames: int = 120,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[bytes, bytes, dict[str, Any]]:
        """Timestamped JPEG frame bundle: (zip bytes, representative JPEG, manifest).

        The zip holds manifest.json and frames/<index>_<ts_ms>.jpg. Frames from the last `pre_roll_sec`
        (when the camera is being watched) precede the trigger time, then frames keep arriving for
        `duration_sec`.
        """
        worker = self.worker(ident, kind)
        worker.acquire_client()
        try:
            trigger_ms = int(time() * 1000)
            deadline = monotonic() + duration_sec
            frames: list[tuple[int, int, bytes, int, int]] = [
                item for item in worker.ring_snapshot() if trigger_ms - pre_roll_sec * 1000 <= item[1] <= trigger_ms
            ]
            last_seq = frames[-1][0] if frames else worker.current_seq()
            while len(frames) < max_frames:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                frame = worker.wait_next_frame(last_seq, timeout=min(remaining, 0.5))
                if frame is None:
                    if not worker.is_running():
                        break
                    continue
                last_seq = frame.seq
                jpeg = frame.clean_jpeg if frame.clean_jpeg is not None else _encode_jpeg(frame.bgr, CLEAN_JPEG_QUALITY)
                if jpeg is not None:
                    frames.append((frame.seq, frame.ts_ms, jpeg, frame.bgr.shape[1], frame.bgr.shape[0]))
            if not frames:
                raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, worker.status()["error"] or "未采集到相机画面")
            spec = worker.spec
        finally:
            worker.release_client()

        serial = worker.serial
        entries = [
            {"index": i, "ts_ms": ts, "offset_ms": ts - trigger_ms, "file": f"frames/{i:04d}_{ts}.jpg"}
            for i, (_, ts, _, _, _) in enumerate(frames)
        ]
        after = [item for item in frames if item[1] >= trigger_ms]
        representative_frame = after[0] if after else frames[-1]
        pressed_ms = (metadata or {}).get("button_pressed_ts_ms")
        manifest = {
            "camera": self.name_of(serial),
            "serial": serial,
            "kind": kind,
            "width": frames[0][3],
            "height": frames[0][4],
            "target_fps": spec.fps,
            "button_pressed_ts_ms": pressed_ms,
            "press_to_trigger_ms": None if pressed_ms is None else trigger_ms - pressed_ms,
            "press_to_capture_ms": None if pressed_ms is None else representative_frame[1] - pressed_ms,
            "capture_ts_ms": representative_frame[1],
            "trigger_ts_ms": trigger_ms,
            "start_ts_ms": frames[0][1],
            "end_ts_ms": frames[-1][1],
            "frame_count": len(frames),
            "pre_roll_sec": pre_roll_sec,
            "duration_sec": duration_sec,
            "frames": entries,
            "metadata": metadata or {},
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            for entry, (_, _, jpeg, _, _) in zip(entries, frames, strict=True):
                archive.writestr(str(entry["file"]), jpeg)
        return buffer.getvalue(), representative_frame[2], manifest

    def close(self) -> None:
        with self._lock:
            workers = list(self._workers.values())
        for worker in workers:
            worker.stop()


# --------------------------------------------------------------------------- human preview gate


class PreviewGate:
    """Switch for the human-viewing streams. Closing it ends every open preview stream; it never
    affects the model API."""

    def __init__(self, enabled: bool = False, on_change: Callable[[], None] | None = None) -> None:
        self._lock = RLock()
        self._enabled = enabled
        self._epoch = 0
        self._viewers = 0
        self.on_change = on_change

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def viewers(self) -> int:
        return self._viewers

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._enabled and not enabled:
                self._epoch += 1  # open streams notice the new epoch and end
            self._enabled = enabled
        self._changed()

    def open_viewer(self) -> tuple[int, Callable[[], bool]]:
        """Register a viewer; returns (token, should_stop). Raises CameraError while closed."""
        with self._lock:
            if not self._enabled:
                raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, "人工视频预览已关闭，请在 /tasks 开启")
            self._viewers += 1
            epoch = self._epoch
        self._changed()
        return epoch, lambda: not self._enabled or epoch != self._epoch

    def close_viewer(self) -> None:
        with self._lock:
            self._viewers = max(0, self._viewers - 1)
        self._changed()

    def state(self, hub: CameraHubProtocol | None) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "viewers": self._viewers,
            "cameras_online": hub.online_count() if hub is not None else 0,
            "cameras_available": hub is not None,
        }
