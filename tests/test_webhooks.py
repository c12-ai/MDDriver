import base64
import hmac
import json
import os
import secrets
import tempfile
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import time
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from mddriver.vision import VisionCoordinator, VisionError
from mddriver.webhook_store import Outbox
from mddriver.webhooks import Webhooks
from tests import required
from tests.test_fastapi_sse import wait_until


class ReceiverServer(ThreadingHTTPServer):
    records: list[tuple[tuple[str, int], Message, bytes]]
    codes: list[int | None]


class Receiver(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_POST(self):
        server = cast(ReceiverServer, self.server)
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        server.records.append((self.client_address, self.headers, raw))
        response = server.codes.pop(0) if server.codes else 204
        if response is None:
            self.close_connection = True
            return
        self.send_response(response)
        self.send_header("Content-Length", "0")
        if response == 302:
            self.send_header("Location", "/must-not-follow")
        self.end_headers()


def endpoint(case):
    tmp = case.enterContext(tempfile.TemporaryDirectory())
    server = case.enterContext(ReceiverServer(("127.0.0.1", 0), Receiver))
    server.records, server.codes = [], []
    worker = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
    worker.start()
    case.addCleanup(server.shutdown)
    url = f"http://127.0.0.1:{server.server_port}/events"
    config = Path(tmp) / "hook.toml"
    config.write_text(f'urls=["{url}"]\nretry_delays=[0.05,0.05,0.05]\n')
    return server, config, url


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.server, self.path, self.url = endpoint(self)
        self.task = SimpleNamespace(id="t", request_id="r", callback_url=self.url, kind="vision")

    def start(self):
        hooks = Webhooks(self.path)
        self.addCleanup(hooks.close)
        return hooks

    def test_lost_ack_backoff_fresh_connections_signed_once_per_attempt(self):
        key = secrets.token_hex(32)
        self.enterContext(patch.dict(os.environ, {"TEST_SIGN_KEY": key}))
        with self.path.open("a") as f:
            f.write('signing_key_env="TEST_SIGN_KEY"\n')
        hooks = self.start()
        self.server.codes = [None, 503, 429, 204]
        hooks.register(self.task)
        wait_until(lambda: hooks.store.report("t")[0]["status"] == "sent")
        records = self.server.records
        self.assertEqual(len(records), 4)
        self.assertEqual(len({r[0] for r in records}), 4)
        self.assertEqual(len({r[1]["webhook-id"] for r in records}), 1)
        self.assertEqual(len({r[2] for r in records}), 1)
        for _, headers, body in records:
            self.assertEqual(headers["Connection"], "close")
            msg = (headers["webhook-id"] + "." + headers["webhook-timestamp"] + ".").encode() + body
            self.assertTrue(
                hmac.compare_digest(
                    hmac.digest(key.encode(), msg, "sha256"), base64.b64decode(headers["webhook-signature"][3:])
                )
            )

    def test_no_redirect_or_late_capture(self):
        hooks = self.start()
        self.server.codes = [302]
        with self.assertLogs("mddriver.webhooks", "WARNING"):
            hooks.register(self.task)
            wait_until(lambda: hooks.store.report("t")[0]["status"] == "failed")
        hooks.emit("t", self.url, "vision.capture_ready", {}, time() - 1)
        wait_until(lambda: hooks.store.report("t")[1]["status"] == "expired")
        self.assertEqual(len(self.server.records), 1)

    def test_restart_sends_terminal_and_marks_unfinished_unknown(self):
        db = Outbox(self.path.parent / "webhooks.sqlite3")
        db.register(self.task)
        db.append("t", "vision.capture_ready", {}, time() + 120)
        self.task.id, self.task.request_id = "t2", "r2"
        db.register(self.task)
        db.append("t2", "task.completed", {"state": "completed"})
        db.close()
        hooks = self.start()
        wait_until(lambda: all(hooks.store.report(t)[-1]["status"] == "sent" for t in ("t", "t2")))
        events = [json.loads(raw)["event"] for _, _, raw in self.server.records]
        self.assertCountEqual(events, ["task.unknown", "task.queued", "task.completed"])
        self.assertEqual(hooks.store.reserved("r")[0], "t")
        self.assertEqual([e["status"] for e in hooks.store.report("t")], ["expired", "expired", "sent"])

    def test_reject_credentials_and_untrusted_destination(self):
        self.path.write_text('urls=["file:///tmp/invalid"]')
        with self.assertRaises(ValueError):
            Webhooks(self.path)


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.snapshots = []
        self.v = VisionCoordinator(self.snapshots.append)
        self.v.register("t", {"program_id": 12, "max_attempts": 2, "decision_timeout_sec": 60})
        capture = self.v.add_capture("t", {"received": None})
        self.v.request_decision("t", capture, ("pass", "fail", "retry_capture"))
        self.before = self.snapshots[-1]

    def test_first_decision_wins_before_and_after_consumption(self):
        first = self.v.submit_decision("t", 1, "pass", None, None)
        with self.assertRaises(VisionError):
            self.v.submit_decision("t", 1, "fail", None, None)
        with self.assertRaises(VisionError):
            self.v.ack_receipt("t", 1, False, None)
        self.assertEqual(self.v.wait_decision("t", 1, lambda: None), first)
        self.v.finish("t", "completed", "done")
        self.assertEqual(self.v.submit_decision("t", 1, "pass", None, None), first)
        self.assertEqual(len(required(self.v.view("t"))["decisions"]), 1)
        self.assertIsNone(self.before["current_capture"]["received"])

    def test_negative_receipt_only_triggers_one_reshoot(self):
        first = self.v.ack_receipt("t", 1, False, None)
        self.assertEqual(self.v.ack_receipt("t", 1, False, None), first)
        with self.assertRaises(VisionError):
            self.v.submit_decision("t", 1, "pass", None, None)
        self.assertEqual(len(required(self.v.view("t"))["decisions"]), 1)

    def test_deadline_and_duplicate_ack(self):
        first = self.v.ack_receipt("t", 1, True, None)
        self.assertEqual(self.v.ack_receipt("t", 1, True, None), first)
        self.v._runs["t"].cutoff = 0
        with self.assertRaises(VisionError):
            self.v.submit_decision("t", 1, "pass", None, None)
