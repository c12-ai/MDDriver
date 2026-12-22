"""Short HTTP requests. Each allowed destination has an isolated retry scheduler."""

import base64
import hmac
import http.client
import logging
import os
import random
import sqlite3
import threading
import time
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from .webhook_store import Outbox

LOG = logging.getLogger(__name__)


class Webhooks:
    def __init__(self, path: Path):
        with path.open("rb") as f:
            cfg = tomllib.load(f)
        urls = cfg.get("urls")
        if not isinstance(urls, list) or not 1 <= len(urls) <= 16:
            raise ValueError("请配置 1–16 个回调地址")
        self.wake = {}
        for url in urls:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.fragment
                or parsed.query
                or not parsed.path
                or parsed.port == 0
                or not url.isascii()
                or any(ord(c) <= 32 or ord(c) == 127 for c in url)
            ):
                raise ValueError("回调仅支持无凭证、查询参数或片段的 HTTP(S) 完整路径")
            self.wake[url] = threading.Event()
        self.key = None
        if "signing_key_env" in cfg:
            key = os.environ.get(cfg["signing_key_env"], "")
            if len(key.encode()) < 32:
                raise ValueError("回调签名环境变量未配置或不足 32 字节")
            self.key = key.encode()
        self.connect_timeout = float(cfg.get("connect_timeout", 1))
        self.read_timeout = float(cfg.get("read_timeout", 2))
        self.delays = cfg.get("retry_delays", [0.5, 1, 2, 4, 8])
        if (
            not 0 < self.connect_timeout <= 10
            or not 0 < self.read_timeout <= 10
            or not isinstance(self.delays, list)
            or len(self.delays) > 12
            or any(type(v) not in (int, float) or not 0 < v <= 300 for v in self.delays)
        ):
            raise ValueError("回调超时或退避间隔配置无效")
        self.store = Outbox(path.parent / cfg.get("database", "webhooks.sqlite3"))
        self.stop = threading.Event()
        self.workers = [
            threading.Thread(target=self._run, args=(url,), name=f"webhook-{i}", daemon=True)
            for i, url in enumerate(self.wake)
        ]
        for worker in self.workers:
            worker.start()

    def register(self, task):
        self.store.register(task)
        self.wake[task.callback_url].set()

    def emit(self, task, url, name, data, deadline=None):
        try:
            if name is None:
                self.store.expire_capture(task)
            else:
                self.store.append(task, name, data, deadline)
                self.wake[url].set()
        except sqlite3.Error:
            # An unavailable disk must not abort a running hardware handshake.
            LOG.exception("回调事件写入失败 task=%s event=%s", task, name)

    def _send(self, url, row):
        target = urlsplit(url)
        cls = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
        connection = cls(target.hostname, target.port, timeout=self.connect_timeout)
        payload = row["payload"].encode()
        stamp = str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "Connection": "close",
            "webhook-id": row["id"],
            "webhook-timestamp": stamp,
        }
        if self.key:
            value = f"{row['id']}.{stamp}.".encode() + payload
            headers["webhook-signature"] = "v1," + base64.b64encode(hmac.digest(self.key, value, "sha256")).decode()
        try:
            connection.connect()
            connection.sock.settimeout(self.read_timeout)
            if row["deadline"] is not None and row["deadline"] <= time.time():
                return "expired", False, 0
            connection.request("POST", target.path, payload, headers)
            with connection.getresponse() as response:
                code = response.status
                retry = response.getheader("Retry-After", "")
                delay = min(int(retry), 300) if retry.isascii() and retry.isdigit() and len(retry) < 10 else 0
                return str(code), code in (408, 429) or 500 <= code < 600, delay
        except (http.client.HTTPException, OSError) as exc:
            return type(exc).__name__, True, 0
        finally:
            connection.close()

    def _deliver(self, url, row):
        result, retryable, delay = self._send(url, row)
        status = "sent" if result.startswith("2") and result.isdigit() else "failed"
        due = time.time()
        attempt = row["attempts"]
        if retryable and attempt < len(self.delays):
            due += max(delay, self.delays[attempt] * random.uniform(0.8, 1.2))
            status = "pending"
        if result == "expired" or (status == "pending" and row["deadline"] is not None and due >= row["deadline"]):
            status = "expired"
        self.store.record(row, status, result, due)
        if status == "failed":
            LOG.warning("回调失败 task=%s event=%s result=%s", row["task"], row["id"], result)

    def _run(self, url):
        wake = self.wake[url]
        while not self.stop.is_set():
            wake.clear()
            try:
                row = self.store.next(url)
                if row is not None:
                    self._deliver(url, row)
                    continue
            except Exception:
                LOG.exception("回调线程异常")
                self.stop.wait(1)
            wake.wait(0.1)

    def close(self):
        self.stop.set()
        for event in self.wake.values():
            event.set()
        deadline = time.monotonic() + self.read_timeout + self.connect_timeout + 1
        for worker in self.workers:
            worker.join(max(0, deadline - time.monotonic()))
        if not any(worker.is_alive() for worker in self.workers):
            self.store.close()
