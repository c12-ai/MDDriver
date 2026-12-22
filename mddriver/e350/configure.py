"""Persistent E350 client settings and operator form defaults."""

import json
import os
import re
import stat
import tomllib
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import NamedTemporaryFile

from .drive import check_entry, check_pickup, policy

TCP_DEFAULTS = {"connect_ms": 1200, "response_ms": 1200, "idle_ms": 15000, "poll_ms": 250}


def process_defaults(settings):
    """Form values in register units. Never use unsaved presets to arm the robot."""
    pickup = {
        "speed": settings.get("robot_pickup_speed", -200),
        "limit": settings.get("robot_pickup_limit", 800),
        "duration_ms": settings.get("robot_pickup_duration_ms", 3000),
    }
    entry = {
        "speed": settings.get("manual_entry_speed", 200),
        "angle": settings.get("manual_entry_angle", 7200),
        "limit": settings.get("manual_entry_limit", 800),
    }
    duration = settings.get("manual_free_duration_ms", 4000)
    enabled = settings.get("manual_entry_enabled", True)
    if type(enabled) is not bool:
        raise ValueError("manual_entry_enabled 需要布尔值")
    if type(duration) is not int or not 100 <= duration <= 5000:
        raise ValueError("manual_free_duration_ms 需要 100–5000 ms 整数")
    check_pickup(pickup, {"rpm": 2000, "maximum": 65535})
    check_entry({"entry": entry, "speed": 2000, "angle": 3600000, "torque": 65535})
    return {
        "torque": settings.get("robot_torque", 1400),
        "angle": settings.get("robot_angle", 72000),
        "speed": settings.get("robot_speed", 600),
        "pickup": pickup,
        "entry": entry,
        "entry_enabled": enabled,
        "free_duration_ms": duration,
        "bounds": {
            "torque_min_nm": settings.get("torque_min_nm", "1.400"),
            "torque_max_nm": settings.get("torque_max_nm", "1.400"),
            "max_rpm": settings.get("max_rpm", 2000),
        },
    }


def timing(settings):
    values = {key: settings.get(key, default) for key, default in TCP_DEFAULTS.items()}
    for key, low, high in (
        ("connect_ms", 100, 5000),
        ("response_ms", 100, 1500),
        ("idle_ms", 0, 60000),
        ("poll_ms", 100, 10000),
    ):
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError(f"{key} 需要 {low}–{high} ms 整数")
    return values


def address(host, port, unit):
    ip = IPv4Address(host)
    if not isinstance(host, str) or ip.is_multicast or ip.is_unspecified or ip.is_reserved:
        raise ValueError("请填写有效的 E350 单播 IPv4 地址")
    if type(port) is not int or not 1 <= port <= 65535 or type(unit) is not int or not 1 <= unit <= 127:
        raise ValueError("端口范围为 1–65535，站号范围为 1–127")
    return str(ip), port


def device_id(endpoint):
    return f"tcp://{endpoint[0]}:{endpoint[1]}"


def limits(settings, endpoint, unit, operator):
    if settings.get("manual", False) is False:
        return None
    if (
        settings["manual"] is not True
        or not all(
            k in settings for k in ("host", "port", "unit", "operator_ip", "torque_min_nm", "torque_max_nm", "max_rpm")
        )
        or type(settings["max_rpm"]) is not int
    ):
        raise ValueError("真机控制需指定设备地址、站号、操作电脑及已核对的扭矩和转速限制")
    return policy(
        unit,
        str(settings["torque_min_nm"]),
        str(settings["torque_max_nm"]),
        settings["max_rpm"],
        device_id(endpoint),
        operator,
    )


def save(path: Path, original: bytes | None, changes: dict) -> bytes:
    """Keep comments, history path and administrator configuration intact."""
    text = (original or b"").decode("utf-8")
    expected = {**tomllib.loads(text), **changes}
    for key, value in changes.items():
        literal = json.dumps(value)
        pattern = rf"(?m)^([ \t]*{key}[ \t]*=[ \t]*)([^#\r\n]*?)([ \t]*(?:#[^\r\n]*)?\r?$)"
        text, count = re.subn(pattern, lambda m, v=literal: m[1] + v + m[3], text, count=1)
        if not count:
            text = f"{key} = {literal}\n" + text
    if tomllib.loads(text) != expected:
        raise ValueError("无法保留原 E350 配置，请检查 TOML 文件")
    raw = text.encode()
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
    try:
        tmp.write_bytes(raw)
        if original is None:
            # Never overwrite a file created by another process during setup.
            os.link(tmp, path)
        else:
            if path.read_bytes() != original:
                raise RuntimeError("E350 配置已在外部修改，请重新启动服务后核对")
            tmp.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return raw
