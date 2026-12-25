"""Recorder, persistence and history export tests. No hardware required."""

import csv
import io
import sqlite3
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from mddriver.e350.history import Recorder, Store

RESULT = struct.pack(">HHIHH", 4, 625, 65537, 913, 2)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Store(Path(self.tmp.name) / "events.db")
        self.monitor = Mock()
        self.monitor.lock = threading.RLock()
        self.rec = Recorder(self.db, self.monitor, lambda: ("/dev/ttyUSB0", ("127.0.0.1", 502), 8))

    def test_upgrade_and_reopen(self):
        path = Path(self.tmp.name) / "old.db"
        db = sqlite3.connect(path)
        with db:
            db.execute("CREATE TABLE records(id INTEGER PRIMARY KEY,stamp,unit,device,counter,number,torque,angle,elapsed,code,gap)")
            db.execute("INSERT INTO records VALUES (1,200,1,'A',NULL,1,100,20,30,0,0)")
        db.close()
        store = Store(path)
        store.commit("A", 1, 1, 100)
        store.commit("A", 1, 2, 101, RESULT, source="robot", owner=("task", "req"), attempt_id="a")
        store = Store(path)
        self.assertEqual(store.query("")["rows"][0]["source"], "legacy")
        row, = store.query("after_id=1")["rows"]
        self.assertEqual((row["driver_task_id"], row["request_id"], row["attempt_id"]), ("task", "req", "a"))
        with self.assertRaises(sqlite3.IntegrityError):
            store.commit("A", 1, 3, 102, RESULT, source="robot", owner=("task", "req"), attempt_id="a")
        self.assertEqual(store.previous("A", 1), 2)

    def poll(self, *responses):
        self.monitor.read.side_effect = [x.to_bytes(4, "big") if isinstance(x, int) else x for x in responses]
        self.rec.poll(1)

    def test_baseline_identical_results_and_reopen(self):
        self.poll(5)
        self.poll(5)
        self.assertEqual(self.db.query("")["total"], 0)
        self.poll(6, RESULT, 6)
        self.poll(6)
        self.poll(7, RESULT, 7)
        self.rec.store = Store(self.db.path)
        self.poll(7)
        rows = self.db.query("")["rows"]
        self.assertEqual([r["counter"] for r in rows], [7, 6])
        self.assertEqual([rows[0][k] for k in ("torque", "angle", "elapsed", "result")], [0.625, 6553.7, 913, "滑牙"])
        self.assertEqual(self.monitor.read.call_args.args[3:], (0x20D7, 2))

    def test_race_timeout_reset_gap_and_wrap(self):
        self.poll(12)
        self.poll(13, RESULT, 14)
        with self.assertRaises(OSError):
            self.poll(14, OSError())
        self.assertEqual(self.db.query("")["total"], 0)
        self.poll(14, RESULT, 14)
        self.poll(0)
        self.assertEqual(self.db.query("")["missed"], 1)
        self.assertEqual(self.db.query("")["total"], 1)
        self.db.commit("other", 2, 0xFFFFFFFF, 10)
        self.db.commit("other", 2, 0, 11, RESULT)
        self.assertEqual(self.db.query("unit=2")["missed"], 0)
        self.assertEqual(self.db.query("unit=2")["total"], 1)

    def test_units_time_snapshot_csv(self):
        self.rec.configure([2, 1, 2])
        self.assertEqual(self.db.units(), [1, 2])
        for bad in ([], [0], [128], [True], "1"):
            with self.assertRaises(ValueError):
                self.rec.configure(bad)
        for unit in (1, 2):
            for n in range(26):
                self.db.commit("test", unit, n, 1000 * n, RESULT)
        query = "start=2000&end=22000&unit=2&tz=480"
        data = self.db.query(query)
        self.assertEqual(data["total"], 20)
        self.assertEqual(len(data["rows"]), 12)
        query += f"&until={data['until']}"
        self.db.commit("test", 2, 26, 2001, RESULT)
        self.assertEqual(len(self.db.query(query + "&page=2")["rows"]), 8)
        raw = b"".join(self.db.query(query, True))
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 21)
        self.assertEqual(rows[1][:7], ["1970-01-01 08:00:21.000", "2", "4", "0.625", "6553.7", "913", "滑牙"])
        self.assertEqual(rows[-1][0], "1970-01-01 08:00:02.000")
        for bad in ("start=100&end=99", "unit=128", "page=0"):
            with self.assertRaises(ValueError):
                self.db.query(bad)


if __name__ == "__main__":
    unittest.main()
