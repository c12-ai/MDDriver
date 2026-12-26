"""Exercise registration without any robot or vehicle controller."""

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from mddriver.task_queue import HISTORY_SIZE, QueueConflict
from mddriver.web import MDDriverRuntime
from tests import required


class TaskReceipts(TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.path = Path(self.directory) / "local.sqlite3"
        self.body = {"request_id": "one", "confirmed": True, "kind": "program", "program_id": 15}
        self.enterContext(patch("mddriver.task_queue._equipment", return_value=()))

    def test_eviction_and_restart_do_not_permit_a_second_dispatch(self):
        with MDDriverRuntime(managed=True, request_db=self.path) as runtime:
            q = required(runtime.task_queue)
            q.pause()
            first = q.submit(self.body)
            self.assertEqual(first, q.submit(self.body))
            with self.assertRaises(QueueConflict):
                q.submit(dict(self.body, program_id=16))
            q.cancel(first.id)
            for n in range(HISTORY_SIZE):
                q.cancel(q.submit(dict(self.body, request_id=str(n))).id)
            self.assertNotIn(first.id, {t["id"] for t in q.view()["history"]})
            self.assertEqual(required(q.request_view("one"))["id"], first.id)
            with self.assertRaises(QueueConflict):
                q.submit(self.body)
            pending = q.submit(dict(self.body, request_id="pending"))
            old = q.view()["generation"]
        with MDDriverRuntime(managed=True, request_db=self.path) as runtime:
            q = required(runtime.task_queue)
            q.pause()
            self.assertNotEqual(old, q.view()["generation"])
            self.assertEqual(required(q.request_view("one"))["state"], "cancelled")
            self.assertEqual(required(q.request_view("pending"))["state"], "unknown")
            self.assertEqual(required(q.task_view(pending.id))["task"]["request_id"], "pending")
            self.assertEqual(required(q.request_view("one"))["parameters"], first.parameters)
            for rid in ("one", "pending"):
                with self.assertRaises(QueueConflict):
                    q.submit(dict(self.body, request_id=rid))
            self.assertFalse(q.has_tasks)

    def test_storage_error_does_not_enqueue(self):
        with MDDriverRuntime(managed=True, request_db=self.path) as runtime:
            q = required(runtime.task_queue)
            q.pause()
            with (
                patch.object(runtime.request_store, "register", side_effect=sqlite3.OperationalError),
                self.assertRaises(QueueConflict),
            ):
                q.submit(self.body)
            self.assertFalse(q.has_tasks)
            self.assertIsNone(q.request_view("one"))

    def test_result_write_failure_holds_subsequent_tasks(self):
        with MDDriverRuntime(managed=True, request_db=self.path) as runtime:
            q = required(runtime.task_queue)
            q.pause()
            first = q.submit(self.body)
            with (
                patch.object(runtime.request_store, "result", side_effect=sqlite3.OperationalError),
                self.assertLogs("mddriver.task_queue", "ERROR"),
            ):
                q.recover([first.id])
            self.assertTrue(q.view()["paused"])
            self.assertIn("未能保存", q.view()["pause_reason"])
