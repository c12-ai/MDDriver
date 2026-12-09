"""In-memory stand-in for CameraHub: same methods, synthetic frames, no hardware or OpenCV."""

from __future__ import annotations

import io
import json
import time
import zipfile
from collections.abc import Callable, Iterator
from http import HTTPStatus
from threading import Lock

from mddriver.cameras import CameraError

SERIALS = {"Head": "CPC2963000LL", "left": "AY3794301SE", "right": "AY379430132"}


def fake_jpeg(label: str) -> bytes:
    return b"\xff\xd8\xff\xe0" + label.encode() + b"\xff\xd9"


class FakeCameraHub:
    def __init__(self) -> None:
        self._lock = Lock()
        self.open_streams = 0
        self.watching = 0
        self.watch_calls: list[float] = []
        self.bursts: list[tuple[str, dict]] = []
        self.fail_burst: str | None = None
        self.closed = False

    def resolve(self, ident: str) -> str | None:
        for name, serial in SERIALS.items():
            if ident in (name, serial) or ident.lower() == name.lower():
                return serial
        return None

    def name_of(self, ident: str) -> str:
        serial = self.resolve(ident)
        return next((n for n, s in SERIALS.items() if s == serial), ident)

    def _require(self, ident: str) -> str:
        serial = self.resolve(ident)
        if serial is None:
            raise CameraError(HTTPStatus.NOT_FOUND, f"相机不存在：{ident}")
        return self.name_of(serial)

    def list_cameras(self) -> list[dict]:
        return [
            {"name": name, "serial": serial, "online": True, "product": "fake", "usb_path": "1-1", "speed_mbps": 5000,
             "streams": {"rgb": {"kind": "rgb", "width": 640, "height": 480, "target_fps": 15,
                                 "supported_modes": [{"width": 640, "height": 480, "fps": [30, 15]}],
                                 "running": False, "clients": 0, "fps": 0.0, "error": None}}}
            for name, serial in SERIALS.items()
        ]

    def rescan(self) -> list[dict]:
        return self.list_cameras()

    def online_count(self) -> int:
        return len(SERIALS)

    def set_mode(self, ident: str, kind: str, width: int, height: int, fps: int) -> dict:
        self._require(ident)
        if (width, height, fps) not in ((640, 480, 15), (640, 480, 30)):
            raise CameraError(HTTPStatus.BAD_REQUEST, "不支持的模式")
        return {"kind": kind, "width": width, "height": height, "target_fps": fps}

    def set_alias(self, ident: str, name: str) -> dict:
        return {"serial": self.resolve(ident), "name": name}

    def capture_photo(self, ident: str, kind: str = "rgb", *, clean: bool = True, timeout: float = 8.0) -> tuple[bytes, int]:
        name = self._require(ident)
        return fake_jpeg(f"{name}-{'clean' if clean else 'hud'}"), int(time.time() * 1000)

    def stream_frames(
        self, ident: str, kind: str = "rgb", *, clean: bool = True, should_stop: Callable[[], bool] = lambda: False
    ) -> Iterator[tuple[int, bytes]]:
        name = self._require(ident)
        with self._lock:
            self.open_streams += 1
        try:
            while not should_stop():
                time.sleep(0.03)
                yield int(time.time() * 1000), fake_jpeg(f"{name}-stream")
        finally:
            with self._lock:
                self.open_streams -= 1

    def begin_watch(self, pre_roll_sec: float = 0.5, kind: str = "rgb") -> None:
        with self._lock:
            self.watching += 1
            self.watch_calls.append(pre_roll_sec)

    def end_watch(self) -> None:
        with self._lock:
            self.watching -= 1

    def capture_burst_zip(
        self, ident: str, kind: str = "rgb", *, duration_sec: float = 2.5, pre_roll_sec: float = 0.5,
        max_frames: int = 120, metadata: dict | None = None,
    ) -> tuple[bytes, bytes, dict]:
        name = self._require(ident)
        if self.fail_burst:
            raise CameraError(HTTPStatus.SERVICE_UNAVAILABLE, self.fail_burst)
        now = int(time.time() * 1000)
        frames = [(now + i * 66, fake_jpeg(f"{name}-{i}")) for i in range(3)]
        pressed = (metadata or {}).get("button_pressed_ts_ms")
        manifest = {
            "camera": name, "serial": SERIALS[name], "kind": kind, "width": 640, "height": 480,
            "button_pressed_ts_ms": pressed,
            "press_to_trigger_ms": None if pressed is None else now - pressed,
            "press_to_capture_ms": None if pressed is None else frames[0][0] - pressed,
            "capture_ts_ms": frames[0][0],
            "trigger_ts_ms": now, "start_ts_ms": frames[0][0], "end_ts_ms": frames[-1][0], "frame_count": len(frames),
            "frames": [{"index": i, "ts_ms": ts, "file": f"frames/{i:04d}_{ts}.jpg"} for i, (ts, _) in enumerate(frames)],
            "metadata": metadata or {},
        }
        self.bursts.append((name, manifest))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("manifest.json", json.dumps(manifest))
            for entry, (_, jpeg) in zip(manifest["frames"], frames, strict=True):
                archive.writestr(str(entry["file"]), jpeg)
        return buffer.getvalue(), frames[0][1], manifest

    def close(self) -> None:
        self.closed = True
