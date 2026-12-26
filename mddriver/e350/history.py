"""Persistent, counter-based acquisition of E350 tightening results."""

import csv
import io
import sqlite3
import struct
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

from . import events
from .telemetry import ExceptionResponse, result_name

PAGE = 12


class ControlBusy(RuntimeError):
    """The controller temporarily owns the connection for an operation."""


class Store:
    def __init__(self, path, initial_unit=1):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS records(
                id INTEGER PRIMARY KEY, stamp INTEGER NOT NULL, unit INTEGER NOT NULL,
                device TEXT NOT NULL, counter INTEGER NOT NULL, number INTEGER NOT NULL,
                torque INTEGER NOT NULL, angle INTEGER NOT NULL, elapsed INTEGER NOT NULL,
                code INTEGER NOT NULL, gap INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS by_stamp ON records(stamp,id);
            CREATE INDEX IF NOT EXISTS by_unit ON records(unit,stamp,id);
            CREATE TABLE IF NOT EXISTS deletion_audit(
                stamp INTEGER NOT NULL, actor TEXT NOT NULL, unit INTEGER NOT NULL,
                start INTEGER NOT NULL, end INTEGER NOT NULL, until_id INTEGER NOT NULL,
                deleted INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS history_instance(singleton INTEGER PRIMARY KEY CHECK(singleton=1), id TEXT NOT NULL);
            INSERT OR IGNORE INTO history_instance VALUES(1, lower(hex(randomblob(16))));
            CREATE TABLE IF NOT EXISTS progress(
                device TEXT, unit INTEGER, counter INTEGER NOT NULL, PRIMARY KEY(device,unit));
            CREATE TABLE IF NOT EXISTS stations(unit INTEGER PRIMARY KEY);
            """)
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {r[1] for r in db.execute("PRAGMA table_info(records)")}
                for name in ("source", "driver_task_id", "request_id", "attempt_id"):
                    if name not in columns:
                        default = " NOT NULL DEFAULT 'legacy'" if name == "source" else ""
                        db.execute(f"ALTER TABLE records ADD COLUMN {name} TEXT{default}")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS by_attempt ON records(attempt_id)")
                db.execute("CREATE INDEX IF NOT EXISTS by_request ON records(request_id,device,unit,driver_task_id,id) "
                           "WHERE source='robot'")
                db.execute("CREATE INDEX IF NOT EXISTS by_collection ON records(device,unit,stamp,id) "
                           "WHERE source IN ('legacy','independent')")
                db.execute("INSERT INTO stations SELECT ? WHERE NOT EXISTS (SELECT 1 FROM stations)", (initial_unit,))

    def units(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [r[0] for r in db.execute("SELECT unit FROM stations ORDER BY unit")]

    def set_units(self, units):
        if not isinstance(units, list) or not units or any(type(u) is not int or not 1 <= u <= 127 for u in units):
            raise ValueError("请输入 1 到 127 之间的站号")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM stations")
            db.executemany("INSERT INTO stations VALUES (?)", [(u,) for u in sorted(set(units))])
            db.execute("DELETE FROM progress WHERE unit NOT IN (SELECT unit FROM stations)")

    def previous(self, device, unit):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT counter FROM progress WHERE device=? AND unit=?", (device, unit)).fetchone()
            return row[0] if row else None

    def commit(self, device, unit, counter, stamp, payload=None, *, source="independent", owner=None, attempt_id=None):
        # Advance the cursor and save the result together, including after a restart.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT counter FROM progress WHERE device=? AND unit=?", (device, unit)).fetchone()
            delta = (counter - row[0]) % (1 << 32) if row else 0
            if row and 0 < delta < 1 << 31:
                if payload is None:
                    raise ValueError("缺少任务数据")
                db.execute(
                    """INSERT INTO records(id,stamp,unit,device,counter,number,torque,angle,elapsed,code,gap,
                                              source,driver_task_id,request_id,attempt_id)
                         VALUES (max(coalesce((SELECT max(id) FROM records),0),
                                     coalesce((SELECT max(until_id) FROM deletion_audit),0))+1,
                                 ?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (stamp, unit, device, counter, *struct.unpack(">HHIHH", payload), delta - 1,
                     source, *(owner or (None, None)), attempt_id),
                )
            db.execute("INSERT OR REPLACE INTO progress VALUES (?,?,?)", (device, unit, counter))

    def delete(self, *, start, end, unit, until, expected, actor):
        # A stale browser must never delete later runs, even after a full clear.
        if not (0 <= start < end <= 253402300799999 and 0 <= unit <= 127 and 0 < until < 2**63 and expected > 0):
            raise ValueError("请核对删除范围")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT coalesce(max(id),0) FROM records").fetchone()[0]
            if until > last:
                raise ValueError("记录已变化，请重新查询")
            removed = db.execute(
                """DELETE FROM records WHERE stamp>=? AND stamp<? AND id<=?
                                  AND (?=0 OR unit=?)""",
                (start, end, until, unit, unit),
            ).rowcount
            if removed != expected:
                raise ValueError("命中记录数已变化，请重新查询")
            db.execute(
                "INSERT INTO deletion_audit VALUES (?,?,?,?,?,?,?)",
                (time.time_ns() // 1000000, actor, unit, start, end, until, removed),
            )
            return removed

    def query(self, query, export=False):
        opts = parse_qs(query, max_num_fields=12, keep_blank_values=True)
        scoped = bool(opts.keys() & {"request_id", "driver_task_id", "capture_id", "device"})
        if scoped:
            required = {"request_id", "capture_id", "device", "unit", "after_id"}
            allowed = required | {"start", "end", "driver_task_id", "page", "until"}
            if (export or not required <= opts.keys() <= allowed
                    or any(len(v) != 1 or not v[0].strip() or len(v[0]) > 256 for v in opts.values())
                    or ("driver_task_id" in opts and not {"start", "end"} <= opts.keys())):
                raise ValueError("原单查询条件不完整")

        else:
            # Ordinary history links may leave optional fields empty.
            opts = {k: v for k, v in opts.items() if v[0]}

        def num(key, default, low, high):
            n = int(opts.get(key, [default])[0])
            if not low <= n <= high:
                raise ValueError("参数超出范围")
            return n

        start = num("start", 0, 0, 253402300799999)
        end = num("end", 253402300799999, 1, 253402300799999)
        page = num("page", 1, 1, 10**9)
        unit = num("unit", 0, 0, 127)
        offset = num("tz", 0, -720, 840)
        if end <= start:
            raise ValueError("结束时间不能早于开始时间")
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            capture = db.execute("SELECT id FROM history_instance").fetchone()[0]
            last = db.execute("SELECT coalesce(max(id),0) FROM records").fetchone()[0]
            until = num("until", last, 0, 2**63 - 1)
            where = " WHERE stamp>=? AND stamp<? AND id<=?"
            args = [start, end, until]
            if "after_id" in opts:
                where += " AND id>?"
                args.append(num("after_id", 0, 0, 2**63 - 1))
            if unit:
                where += " AND unit=?"
                args.append(unit)
            if scoped:
                if not unit or opts["capture_id"][0] != capture:
                    raise ValueError("采集实例或站号已变化")
                device, rid = opts["device"][0], opts["request_id"][0]
                after = num("after_id", 0, 0, 2**63 - 1)
                # A directly owned attempt may have a skewed clock. Only independent
                # observations are time-window candidates for manual reconciliation.
                where = " WHERE id IN (SELECT id FROM records WHERE source='robot' AND request_id=? " \
                        "AND device=? AND unit=? AND id>? AND id<=?"
                args = [rid, device, unit, after, until]
                if "driver_task_id" in opts:
                    where += " AND driver_task_id=? UNION ALL SELECT id FROM records WHERE " \
                             "source IN ('legacy','independent') AND device=? AND unit=? " \
                             "AND stamp>=? AND stamp<? AND id>? AND id<=?"
                    args.extend([opts["driver_task_id"][0], device, unit, start, end, after, until])
                where += ")"
            sql = "SELECT * FROM records" + where + " ORDER BY stamp DESC,id DESC"
            if export:
                return self.csv_rows(sql, args, offset)
            summary = dict(
                db.execute(
                    """SELECT count(*) AS total,coalesce(sum(code=0),0) AS ok,
                       avg(torque)/1000 AS average,coalesce(sum(gap),0) AS missed FROM records"""
                    + where,
                    args,
                ).fetchone()
            )
            rows = db.execute(sql + " LIMIT ? OFFSET ?", (*args, PAGE, (page - 1) * PAGE))
            return dict(summary, attribution_version=2, order_filter_version=1, capture_id=capture,
                        scope={key: opts[key][0] for key in opts if key not in ("page", "until")} if scoped else None,
                        rows=[self.format_row(r) for r in rows], page=page, size=PAGE, until=until)

    @staticmethod
    def format_row(row):
        record = dict(row)
        record["torque"] /= 1000
        record["angle"] /= 10
        record["result"] = result_name(record["code"])
        return record

    def csv_rows(self, sql, args, offset):
        zone = timezone(timedelta(minutes=offset))
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                [
                    "时间 (" + str(zone) + ")",
                    "从站号",
                    "任务号",
                    "扭矩 (N·m)",
                    "角度 (°)",
                    "耗时 (ms)",
                    "结果",
                    "累计次数",
                    "此前缺失次数",
                    "设备地址",
                ]
            )
            yield buf.getvalue().encode("utf-8-sig")
            for r in db.execute(sql, args):
                buf.seek(0)
                buf.truncate()
                stamp = datetime.fromtimestamp(r["stamp"] / 1000, zone).isoformat(" ", timespec="milliseconds")[:-6]
                writer.writerow(
                    [
                        stamp,
                        r["unit"],
                        r["number"],
                        f"{r['torque'] / 1000:.3f}",
                        f"{r['angle'] / 10:.1f}",
                        r["elapsed"],
                        result_name(r["code"]),
                        r["counter"],
                        r["gap"],
                        r["device"] if r["device"].startswith(("tcp://", "/")) else "设备 " + r["device"],
                    ]
                )
                yield buf.getvalue().encode()


class Recorder:
    def __init__(self, store, monitor, endpoint):
        self.store = store
        self.monitor = monitor
        self.endpoint = endpoint
        self.states = {}
        self.lock = threading.RLock()
        self.units = store.units()
        self.stop = threading.Event()

    def configure(self, units):
        with self.lock:
            self.store.set_units(units)
            self.units = self.store.units()
            self.states = {u: v for u, v in self.states.items() if u in self.units}

    def poll(self, unit):
        with self.monitor.lock:
            device, address, pid = self.endpoint()

            def counter():
                return int.from_bytes(self.monitor.read(address, pid, unit, 0x20D7, 2), "big")

            value = counter()
            stamp = time.time_ns() // 1000000
            prev = self.store.previous(device, unit)
            if prev == value:
                return
            payload = None
            if prev is not None and (value - prev) % (1 << 32) < 1 << 31:
                payload = self.monitor.read(address, pid, unit, 0x20C8, 6)
                if counter() != value:
                    return  # a newer completion arrived mid-read, resample
            self.store.commit(device, unit, value, stamp, payload)
            events.emit("recording_counter", unit=unit, before=prev, after=value, result=payload is not None)

    def run(self):
        while not self.stop.is_set():
            for unit in self.units:
                if self.stop.is_set():
                    return
                with self.lock:
                    if unit not in self.units:
                        continue
                    previous = self.states.get(unit)
                    try:
                        self.poll(unit)
                        self.states[unit] = "采集中"
                    except ExceptionResponse as exc:
                        self.states[unit] = str(exc)
                    except sqlite3.Error:
                        self.states[unit] = "数据库写入失败"
                    except ControlBusy:
                        self.states[unit] = "电批操作中，暂缓采集"
                    except (OSError, ValueError, KeyError, RuntimeError):
                        self.states[unit] = "等待设备连接"
                    if previous != self.states[unit]:
                        events.emit("recording", unit=unit, status=self.states[unit])
                self.stop.wait(0.01)
            self.stop.wait(self.monitor.interval if "采集中" in self.states.values() else max(1, self.monitor.interval))
