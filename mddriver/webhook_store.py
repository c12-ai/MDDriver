"""Single-process SQLite outbox. Persist notifications, never device commands."""

import json
import sqlite3
from contextlib import contextmanager
from threading import Lock
from time import time
from uuid import uuid4


class Outbox:
    def __init__(self, path):
        self.lock = Lock()
        self.db = sqlite3.connect(path, timeout=0.25, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.transaction() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS requests(
                  request_id TEXT PRIMARY KEY, task TEXT UNIQUE NOT NULL, kind TEXT NOT NULL,
                  parameters TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS subscriptions(
                  task TEXT PRIMARY KEY, request_id TEXT UNIQUE, url TEXT NOT NULL, kind TEXT NOT NULL,
                  seq INTEGER NOT NULL DEFAULT 0, terminal INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS deliveries(
                  id TEXT PRIMARY KEY, task TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL,
                  payload TEXT NOT NULL, due REAL NOT NULL, deadline REAL, attempts INTEGER DEFAULT 0,
                  status TEXT DEFAULT 'pending', last_result TEXT, UNIQUE(task,seq));
                CREATE INDEX IF NOT EXISTS pending ON deliveries(status,due);
            """)
            db.execute(
                "UPDATE requests SET state='unknown', message='服务重启，需现场核对执行结果' "
                "WHERE state IN ('queued','running')"
            )
            # The in-memory executor and capture store do not survive a restart.
            for row in db.execute("SELECT task FROM subscriptions WHERE terminal=0").fetchall():
                db.execute("UPDATE deliveries SET status='expired' WHERE task=? AND status='pending'", (row[0],))
                self._append(
                    db, row[0], "task.unknown", {"state": "unknown", "message": "服务重启，需现场核对执行结果"}
                )

    @contextmanager
    def transaction(self):
        with self.lock, self.db:
            yield self.db

    def reserved(self, request_id):
        with self.transaction() as db:
            return db.execute(
                "SELECT task FROM requests WHERE request_id=? UNION SELECT task FROM subscriptions WHERE request_id=?",
                (request_id, request_id),
            ).fetchone()

    def receipt(self, *, request_id=None, task_id=None):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM requests WHERE request_id=? OR task=?", (request_id, task_id)).fetchone()
            if not row:
                return None
            return {
                "id": row["task"],
                "request_id": row["request_id"],
                "kind": row["kind"],
                "parameters": json.loads(row["parameters"]),
                "state": row["state"],
                "message": row["message"],
            }

    def result(self, task_id, state, message):
        with self.transaction() as db:
            db.execute("UPDATE requests SET state=?, message=? WHERE task=?", (state, message, task_id))

    def register(self, task):
        with self.transaction() as db:
            if task.request_id is not None:
                db.execute(
                    "INSERT INTO requests VALUES(?,?,?,?, 'queued', '等待调度')",
                    (
                        task.request_id,
                        task.id,
                        task.kind,
                        json.dumps(getattr(task, "parameters", {}), sort_keys=True, allow_nan=False),
                    ),
                )
            if not task.callback_url:
                return
            db.execute(
                "INSERT INTO subscriptions(task,request_id,url,kind) VALUES(?,?,?,?)",
                (task.id, task.request_id, task.callback_url, task.kind),
            )
            self._append(db, task.id, "task.queued", {"state": "queued"})

    @staticmethod
    def _append(db, task, name, data, deadline=None):
        sub = db.execute("SELECT * FROM subscriptions WHERE task=? AND terminal=0", (task,)).fetchone()
        if not sub:
            return
        terminal = name in ("task.completed", "task.failed", "task.cancelled", "task.unknown")
        if terminal:
            db.execute(
                "UPDATE requests SET state=?,message=? WHERE task=?",
                (name.split(".")[1], data.get("message", ""), task),
            )
        if terminal or name.startswith("vision."):
            db.execute(
                """UPDATE deliveries SET status='expired' WHERE task=? AND status='pending'
                       AND deadline IS NOT NULL""",
                (task,),
            )
        seq = sub["seq"] + 1
        now = time()
        body = dict(
            data,
            event=name,
            task_id=task,
            request_id=sub["request_id"],
            kind=sub["kind"],
            event_seq=seq,
            occurred_at=now,
            deadline=deadline,
        )
        db.execute("UPDATE subscriptions SET seq=?, terminal=? WHERE task=?", (seq, terminal, task))
        db.execute(
            "INSERT INTO deliveries(id,task,seq,name,payload,due,deadline) VALUES(?,?,?,?,?,?,?)",
            (uuid4().hex, task, seq, name, json.dumps(body, ensure_ascii=False), now, deadline),
        )

    def append(self, task, name, data, deadline=None):
        with self.transaction() as db:
            self._append(db, task, name, data, deadline)

    def expire_capture(self, task):
        with self.transaction() as db:
            db.execute(
                "UPDATE deliveries SET status='expired' WHERE task=? AND status='pending' AND deadline IS NOT NULL",
                (task,),
            )

    def next(self, url):
        with self.transaction() as db:
            now = time()
            db.execute("UPDATE deliveries SET status='expired' WHERE status='pending' AND deadline<=?", (now,))
            return db.execute(
                """SELECT d.* FROM deliveries d JOIN subscriptions s ON d.task=s.task
                WHERE status='pending' AND s.url=? AND due<=?
                ORDER BY due, d.rowid LIMIT 1""",
                (url, now),
            ).fetchone()

    def record(self, row, status, result, due):
        with self.transaction() as db:
            # A decision can arrive before the HTTP acknowledgement.
            db.execute(
                """UPDATE deliveries SET attempts=attempts+1, last_result=?, due=?,
                       status=CASE WHEN status='expired' AND ?!='sent' THEN status ELSE ? END
                       WHERE id=?""",
                (result, due, status, status, row["id"]),
            )

    def report(self, task):
        with self.transaction() as db:
            return [
                dict(r)
                for r in db.execute(
                    """SELECT id AS webhook_id,seq AS event_seq,name AS event,
                    status, attempts, last_result,deadline FROM deliveries WHERE task=? ORDER BY seq""",
                    (task,),
                )
            ]

    def close(self):
        with self.lock:
            self.db.close()
