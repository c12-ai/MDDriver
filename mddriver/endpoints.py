"""Persist only a verified transport endpoint in the service's startup file."""

import json
import os
import re
import stat
from dataclasses import replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from .agv import AgvConfig, load_agv_config
from .config import RobotConfig, load_robot_config


def save_endpoint(path: Path, config: RobotConfig | AgvConfig) -> None:
    path = path.resolve(strict=True)
    original = path.read_bytes()
    if isinstance(config, RobotConfig):
        load = load_robot_config
        current = load(path)
        updates = {"host": config.host, "port": config.port}
        # Do not transfer control-word ownership to a new controller on restart.
        if (current.host, current.port) != (config.host, config.port) or not config.exclusive_control_word:
            updates["exclusive_control_word"] = False
    else:
        load = load_agv_config
        current = load(path)
        fields = ("host", "status_port", "control_port", "navigation_port", "config_port", "operation_port")
        updates = {key: getattr(config, key) for key in fields}
    expected = replace(current, **updates)
    if current == expected:
        return

    # Preserve comments, mapping tables, multi-line station lists and unrelated options.
    text = original.decode("utf-8")
    for key, value in updates.items():
        pattern = rf'(?m)^([ \t]*{key}[ \t]*=[ \t]*)([^#\r\n]*?)([ \t]*(?:#[^\r\n]*)?\r?$)'
        literal = json.dumps(value)
        text, count = re.subn(pattern, lambda m, value=literal: m[1] + value + m[3], text, count=1)
        if not count:
            text = f"{key} = {literal}\n" + text

    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
    try:
        tmp.write_bytes(text.encode("utf-8"))
        if load(tmp) != expected or path.read_bytes() != original:
            raise ValueError("配置校验失败或文件已更改")
        tmp.chmod(stat.S_IMODE(path.stat().st_mode))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
