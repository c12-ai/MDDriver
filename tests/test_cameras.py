"""CameraHub, StreamWorker and PreviewGate without hardware: a synthetic worker feeds real OpenCV frames."""

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from time import sleep, time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np

from mddriver import cameras
from mddriver.cameras import CameraError, CameraHub, CameraInfo, PreviewGate, StreamSpec, StreamWorker

FORMATS = """ioctl: VIDIOC_ENUM_FMT
\tType: Video Capture

\t[0]: 'YUYV' (YUYV 4:2:2)
\t\tSize: Discrete 424x240
\t\t\tInterval: Discrete 0.017s (60.000 fps)
\t\t\tInterval: Discrete 0.033s (30.000 fps)
\t\tSize: Discrete 640x480
\t\t\tInterval: Discrete 0.033s (30.000 fps)
\t[1]: 'MJPG' (Motion-JPEG, compressed)
\t\tSize: Discrete 1280x720
\t\t\tInterval: Discrete 0.067s (15.000 fps)
\t\tSize: Discrete 640x480
\t\t\tInterval: Discrete 0.033s (30.000 fps)
\t\t\tInterval: Discrete 0.067s (15.000 fps)
\t[2]: 'Z16 ' (16-bit Depth)
\t\tSize: Discrete 640x400
\t\t\tInterval: Discrete 0.067s (15.000 fps)
"""
MODES = ((640, 480, 15), (640, 480, 30), (1280, 720, 15))


class SyntheticWorker(StreamWorker):
    """Publishes small numbered frames at about 30 fps instead of opening a V4L2 device."""

    def _run_opencv(self, event, spec):
        count = 0
        while not self._should_stop(event):
            count += 1
            frame = np.full((spec.height // 10, spec.width // 10, 3), count % 255, np.uint8)
            self._publish(event, frame, "SYNTHETIC", 30.0)
            event.wait(1 / 30)


def camera(serial="SN1"):
    spec = StreamSpec("rgb", "/dev/video-test", "opencv_rgb", "MJPG", 640, 480, 15, "RGB", MODES)
    return CameraInfo(serial, "Gemini", "1-2", 5000, {"rgb": spec})


class FormatParsingTests(unittest.TestCase):
    def test_list_formats_ext_groups_sizes_and_rates_per_fourcc(self):
        with patch.object(cameras.subprocess, "run", return_value=SimpleNamespace(stdout=FORMATS)):
            formats = cameras._list_v4l2_formats_ext("/dev/video0")
        self.assertEqual(set(formats), {"YUYV", "MJPG", "Z16 "})
        self.assertEqual(formats["MJPG"], [(640, 480, 30), (640, 480, 15), (1280, 720, 15)])
        self.assertEqual(formats["YUYV"][0], (424, 240, 60))
        self.assertEqual(cameras.group_modes(tuple(formats["MJPG"]))[0], {"width": 640, "height": 480, "fps": [30, 15]})

    def test_metadata_node_without_formats_is_empty(self):
        with patch.object(cameras.subprocess, "run", return_value=SimpleNamespace(stdout="ioctl: VIDIOC_ENUM_FMT\n")):
            self.assertEqual(cameras._list_v4l2_formats_ext("/dev/video1"), {})

    def test_pick_mode_prefers_the_exact_then_the_closest_mode(self):
        self.assertEqual(cameras.pick_mode(MODES, (640, 480, 15)), (640, 480, 15))
        self.assertEqual(cameras.pick_mode(MODES, (640, 400, 15)), (640, 480, 15))
        self.assertEqual(cameras.pick_mode(MODES, (1920, 1080, 30)), (1280, 720, 15))


class RenderingTests(unittest.TestCase):
    def test_depth_and_ir_render_to_bgr_images(self):
        depth = np.zeros((40, 60), np.uint16)
        depth[10:30, 10:50] = np.arange(500, 1700, 30, dtype=np.uint16).repeat(2)[:20].reshape(20, 1)
        image, label = cameras._render_depth(depth)
        self.assertEqual((image.shape, image.dtype), ((40, 60, 3), np.uint8))
        self.assertIn("DEPTH 60x40", label)
        self.assertEqual(cameras._render_depth(np.zeros((8, 8), np.uint16))[0].shape, (8, 8, 3))
        image, label = cameras._render_ir(np.full((8, 8), 5, np.uint8))
        self.assertEqual(image.shape, (8, 8, 3))
        self.assertIn("IR 8x8", label)


class InfraredStartupTests(unittest.TestCase):
    def setUp(self):
        found = camera()
        found.streams["depth"] = StreamSpec("depth", "/dev/depth", "opencv_y16", "Y16 ", 640, 400, 15, "depth")
        found.streams["ir"] = StreamSpec("ir", "/dev/ir", "opencv_grey", "GREY", 640, 400, 15, "ir")
        with patch.object(cameras, "discover_orbbec_cameras", return_value=[found]):
            self.hub = CameraHub()
        self.addCleanup(self.hub.close)
        self.ir = self.hub.worker("SN1", "ir")
        self.depth = self.hub.worker("SN1", "depth")
        self.warm = self.enterContext(patch.object(self.depth, "fresh_frame"))
        self.ir._clients = 1

    def test_timeout_warms_same_depth_and_reopens_ir_only(self):
        self.assertIsNone(self.hub.worker("SN1", "rgb").ir_startup_depth)
        stalled, active = Mock(), Mock()
        stalled.read.return_value = False, None
        active.read.return_value = True, np.ones((8, 8), dtype=np.uint8)
        with patch.object(self.ir, "_open_opencv", side_effect=[stalled, active]), patch.object(
            self.ir, "_publish", side_effect=lambda *args: self.ir._stop_event.set()
        ) as publish:
            self.ir._run_opencv(self.ir._stop_event, self.ir.spec)
        publish.assert_called_once()
        self.warm.assert_called_once_with(timeout=1.0)
        stalled.release.assert_called_once()
        active.release.assert_called_once()

    def test_stalled_ir_recovery_is_bounded(self):
        cap = Mock()
        cap.read.return_value = False, None
        self.warm.side_effect = CameraError(503, "no depth")
        with patch.object(self.ir, "_open_opencv", return_value=cap):
            self.ir._run_opencv(self.ir._stop_event, self.ir.spec)
        self.assertEqual(cap.release.call_count, 3)
        self.assertEqual(self.warm.call_count, 2)
        self.assertIn("timed out", self.ir.status()["error"])


class CameraHubTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "cameras.json"
        self.path.write_text(
            json.dumps({"cameras": [{"serial": "SN1", "name": "Head"}, {"serial": "SN9", "name": "ghost"}]})
        )
        self.found = [camera()]
        self.enterContext(patch.object(cameras, "discover_orbbec_cameras", side_effect=lambda: list(self.found)))
        self.enterContext(patch.object(cameras, "StreamWorker", SyntheticWorker))
        self.enterContext(patch.object(cameras, "IDLE_STOP_SECONDS", 0.3))
        self.hub = self.make_hub()

    def make_hub(self):
        hub = CameraHub(self.path)
        self.addCleanup(hub.close)
        return hub

    def test_cameras_are_listed_in_configured_order_and_offline_ones_stay(self):
        listed = self.hub.list_cameras()
        self.assertEqual([(c["name"], c["serial"], c["online"]) for c in listed], [("Head", "SN1", True), ("ghost", "SN9", False)])
        self.assertEqual(listed[1]["streams"], {})
        self.assertEqual(self.hub.online_count(), 1)
        self.assertEqual({self.hub.resolve(i) for i in ("Head", "head", "HEAD", "SN1")}, {"SN1"})
        self.assertIsNone(self.hub.resolve("nobody"))
        self.assertEqual(self.hub.list_cameras()[0]["streams"]["rgb"]["supported_modes"][0]["fps"], [30, 15])

        self.found.append(camera("SN2"))  # a new camera is appended under its serial number
        self.hub.rescan()
        self.assertEqual([c["name"] for c in self.hub.list_cameras()], ["Head", "ghost", "SN2"])
        saved = json.loads(self.path.read_text())["cameras"]
        self.assertEqual((saved[0]["last_usb_path"], saved[2]["serial"]), ("1-2", "SN2"))

    def test_alias_is_validated_unique_and_persisted(self):
        for bad in ("", "has space", "x" * 33, "ghost", "GHOST", "SN9"):
            with self.assertRaises(CameraError) as caught:
                self.hub.set_alias("Head", bad)
            self.assertEqual(caught.exception.status, 400, bad)
        self.assertEqual(self.hub.set_alias("SN1", "left"), {"serial": "SN1", "name": "left"})
        self.assertEqual(self.hub.resolve("Head"), None)
        self.assertEqual(self.make_hub().resolve("left"), "SN1")
        with self.assertRaises(CameraError) as caught:
            self.hub.set_alias("nobody", "right")
        self.assertEqual(caught.exception.status, 404)

    def test_mode_is_checked_applied_and_remembered(self):
        for bad in ((1, 1, 1), (640, 480, 60)):
            with self.assertRaises(CameraError) as caught:
                self.hub.set_mode("Head", "rgb", *bad)
            self.assertEqual(caught.exception.status, 400)
        status = self.hub.set_mode("Head", "rgb", 1280, 720, 15)
        self.assertEqual((status["width"], status["height"]), (1280, 720))
        self.assertEqual(json.loads(self.path.read_text())["cameras"][0]["streams"]["rgb"], {"width": 1280, "height": 720, "fps": 15})
        remembered = self.make_hub().list_cameras()[0]["streams"]["rgb"]
        self.assertEqual((remembered["width"], remembered["height"]), (1280, 720))
        with self.assertRaises(CameraError) as caught:
            self.hub.set_mode("ghost", "rgb", 640, 480, 15)
        self.assertEqual(caught.exception.status, 503)  # offline
        with self.assertRaises(CameraError) as caught:
            self.hub.set_mode("Head", "depth", 640, 480, 15)
        self.assertEqual(caught.exception.status, 503)  # no such stream on this camera

    def test_photo_is_fresh_and_the_camera_is_released_when_idle(self):
        called = int(time() * 1000)
        jpeg, stamp = self.hub.capture_photo("Head")
        self.assertEqual(jpeg[:3], b"\xff\xd8\xff")
        self.assertGreaterEqual(stamp, called)
        clean = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        assert clean is not None
        self.assertEqual(clean.shape, (48, 64, 3))
        hud, _ = self.hub.capture_photo("SN1", clean=False)
        self.assertNotEqual(hud, jpeg)
        with self.assertRaises(CameraError) as caught:
            self.hub.capture_photo("nobody")
        self.assertEqual(caught.exception.status, 404)
        with self.assertRaises(CameraError) as caught:
            self.hub.capture_photo("ghost")
        self.assertEqual(caught.exception.status, 503)
        sleep(0.8)
        status = self.hub.list_cameras()[0]["streams"]["rgb"]
        self.assertEqual((status["running"], status["clients"]), (False, 0))

    def test_stream_yields_increasing_timestamps_and_releases_the_client(self):
        seen = []
        stop = False

        def should_stop():
            return stop

        for stamp, jpeg in self.hub.stream_frames("Head", clean=True, should_stop=should_stop):
            seen.append(stamp)
            self.assertEqual(jpeg[:3], b"\xff\xd8\xff")
            if len(seen) == 4:
                stop = True
        self.assertEqual(seen, sorted(seen))
        self.assertEqual(self.hub.list_cameras()[0]["streams"]["rgb"]["clients"], 0)

    def test_burst_zip_includes_pre_roll_frames_before_the_trigger(self):
        self.hub.begin_watch(0.5)
        self.hub.begin_watch(0.5)  # nested watch is counted
        sleep(0.5)  # the warm camera has been buffering
        zip_bytes, photo, manifest = self.hub.capture_burst_zip(
            "Head", duration_sec=0.4, pre_roll_sec=0.4, metadata={"task": "t1"}
        )
        offsets = [entry["offset_ms"] for entry in manifest["frames"]]
        self.assertTrue(any(o < 0 for o in offsets), offsets)  # pre-roll
        self.assertTrue(any(o >= 0 for o in offsets), offsets)  # after the trigger
        self.assertEqual(offsets, sorted(offsets))
        self.assertGreaterEqual(manifest["frame_count"], 6)
        self.assertEqual((manifest["camera"], manifest["serial"], manifest["metadata"]), ("Head", "SN1", {"task": "t1"}))
        self.assertEqual((manifest["width"], manifest["height"]), (64, 48))
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
        self.assertEqual(archive.namelist()[0], "manifest.json")
        self.assertEqual(len(archive.namelist()), 1 + manifest["frame_count"])
        self.assertEqual(json.loads(archive.read("manifest.json"))["frames"], manifest["frames"])
        for entry in manifest["frames"]:
            self.assertRegex(entry["file"], rf"^frames/\d{{4}}_{entry['ts_ms']}\.jpg$")
            self.assertEqual(archive.read(entry["file"])[:3], b"\xff\xd8\xff")
        self.assertEqual(photo[:3], b"\xff\xd8\xff")
        stamps = [entry["ts_ms"] for entry in manifest["frames"]]
        self.assertEqual(stamps, sorted(stamps))

        capped = self.hub.capture_burst_zip("Head", duration_sec=1.0, pre_roll_sec=0, max_frames=3)[2]
        self.assertEqual(capped["frame_count"], 3)
        self.hub.end_watch()
        self.assertTrue(self.hub.list_cameras()[0]["streams"]["rgb"]["running"])  # still watched once
        self.hub.end_watch()
        sleep(0.8)
        self.assertFalse(self.hub.list_cameras()[0]["streams"]["rgb"]["running"])
        self.hub.end_watch()  # extra calls are harmless
        with self.assertRaises(CameraError):
            self.hub.capture_burst_zip("ghost")

    def test_changing_the_mode_restarts_a_running_stream_with_the_new_size(self):
        self.hub.begin_watch(0.2)
        first = cv2.imdecode(np.frombuffer(self.hub.capture_photo("Head")[0], np.uint8), cv2.IMREAD_COLOR)
        assert first is not None
        self.assertEqual(first.shape, (48, 64, 3))
        self.hub.set_mode("Head", "rgb", 1280, 720, 15)
        jpeg, _ = self.hub.capture_photo("Head")
        resized = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        assert resized is not None
        self.assertEqual(resized.shape, (72, 128, 3))
        self.hub.end_watch()


class PreviewGateTests(unittest.TestCase):
    def test_closed_by_default_and_closing_ends_open_viewers(self):
        gate = PreviewGate()
        with self.assertRaises(CameraError) as caught:
            gate.open_viewer()
        self.assertEqual(caught.exception.status, 503)
        gate.set_enabled(True)
        _, first_stop = gate.open_viewer()
        _, second_stop = gate.open_viewer()
        self.assertEqual((gate.viewers, first_stop(), second_stop()), (2, False, False))
        gate.set_enabled(False)
        self.assertEqual((first_stop(), second_stop()), (True, True))
        gate.set_enabled(True)
        _, new_stop = gate.open_viewer()
        self.assertEqual((first_stop(), new_stop()), (True, False))  # old viewers stay closed
        gate.close_viewer()
        gate.close_viewer()
        gate.close_viewer()
        self.assertEqual(gate.viewers, 0)
        self.assertEqual(gate.state(None), {"enabled": True, "viewers": 0, "cameras_online": 0, "cameras_available": False})


if __name__ == "__main__":
    unittest.main()
