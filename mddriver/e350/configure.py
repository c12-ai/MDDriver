"""MDDriver's E350 client settings. Only the endpoint and task 0 limits are editable."""

import json
import os
import re
import stat
import tomllib
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import NamedTemporaryFile

from .drive import policy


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
