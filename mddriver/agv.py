"""Flexiv AMR SDK (SEER) client adapter for AGV station calling and telemetry."""

from __future__ import annotations

import math
import time
import tomllib
from dataclasses import asdict, dataclass
from ipaddress import ip_address
from pathlib import Path
from threading import Lock

try:
    import flexiv_amr as _flexiv_amr
except ImportError:  # pragma: no cover - depends on interpreter version/platform
    _flexiv_amr = None


DEFAULT_STATUS_PORT = 19204
DEFAULT_CONTROL_PORT = 19205
DEFAULT_NAVIGATION_PORT = 19206
DEFAULT_CONFIG_PORT = 19207
DEFAULT_OPERATION_PORT = 19210
DEFAULT_TIMEOUT_MS = 3000

_NAV_STATUS_LABELS = {
    0: "无任务",
    1: "等待中",
    2: "导航中",
    3: "已暂停",
    4: "已完成",
    5: "失败",
    6: "已取消",
}

_BLOCK_REASON_LABELS = {
    0: "超声波",
    1: "激光雷达",
    2: "防跌落传感器",
    3: "防碰撞传感器",
    4: "红外传感器",
    5: "锁定",
    6: "动态障碍物",
    7: "虚拟激光点",
    8: "3D 相机",
    9: "测距传感器",
    10: "DI 超声波",
}

_LOCATION_STATUS_LABELS = {
    0: "定位失败",
    1: "定位成功",
    2: "重定位中",
    3: "定位完成",
}


class AgvError(Exception):
    """Communication or SDK failure while talking to the AGV."""


class AgvDispatchUnknown(AgvError):
    """The navigation request may have reached the AGV."""


class AgvRejected(Exception):
    """Safety interlock, validation, or controller-side rejection."""


def sdk_available() -> bool:
    return _flexiv_amr is not None


def _require_sdk():
    if _flexiv_amr is None:
        raise AgvError(
            "未安装 flexiv_amr SDK（请使用 Python 3.12 并安装对应平台的 flexiv_amr wheel）"
        )
    return _flexiv_amr


def _int_between(value: object, minimum: int, maximum: int) -> bool:
    return type(value) is int and minimum <= value <= maximum


def _validate_station_name(value: object, label: str = "站点 ID") -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label}必须是字符串")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 64:
        raise ValueError(f"{label}长度必须在 1–64 字符之间")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"{label}包含无效控制字符")
    return cleaned


def parse_station_list(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("常用站点必须是字符串列表")
    if len(raw) > 32:
        raise ValueError("常用站点最多配置 32 个")
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        station = _validate_station_name(item, "常用站点")
        if station not in seen:
            seen.add(station)
            result.append(station)
    return tuple(result)


def parse_target_stations(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("请至少填写一个目标站点 ID")
    if len(raw) > 16:
        raise ValueError("单次路径最多支持 16 个目标站点")
    return tuple(_validate_station_name(item, "目标站点 ID") for item in raw)


def validate_navigation_options(max_speed: object, angle: object, method: object) -> None:
    if max_speed is not None and (
        type(max_speed) not in (int, float) or not 0.05 <= max_speed <= 3.0
    ):
        raise ValueError("最大线速度必须在 0.05–3.0 m/s 之间")
    if angle is not None and (
        type(angle) not in (int, float) or not -2 * math.pi <= angle <= 2 * math.pi
    ):
        raise ValueError("目标朝向角必须在 −6.28 至 6.28 rad 之间")
    if method not in (None, "", "forward", "backward"):
        raise ValueError("行驶方向仅支持 forward 或 backward")


@dataclass(frozen=True)
class AgvConfig:
    host: str = "192.168.192.5"
    status_port: int = DEFAULT_STATUS_PORT
    control_port: int = DEFAULT_CONTROL_PORT
    navigation_port: int = DEFAULT_NAVIGATION_PORT
    config_port: int = DEFAULT_CONFIG_PORT
    operation_port: int = DEFAULT_OPERATION_PORT
    connect_timeout_ms: int = DEFAULT_TIMEOUT_MS
    send_timeout_ms: int = DEFAULT_TIMEOUT_MS
    recv_timeout_ms: int = DEFAULT_TIMEOUT_MS
    stations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        try:
            address = (
                ip_address(self.host.strip()) if isinstance(self.host, str) else None
            )
        except ValueError:
            address = None
        if address is None or address.version != 4:
            raise ValueError("请填写有效的 AGV IPv4 地址")
        object.__setattr__(self, "host", str(address))
        for field_name, label in (
            ("status_port", "状态端口"),
            ("control_port", "控制端口"),
            ("navigation_port", "导航端口"),
            ("config_port", "配置端口"),
            ("operation_port", "操作端口"),
        ):
            if not _int_between(getattr(self, field_name), 1, 65535):
                raise ValueError(f"{label}必须填写 1–65535 的整数")
        for field_name, label in (
            ("connect_timeout_ms", "连接超时"),
            ("send_timeout_ms", "发送超时"),
            ("recv_timeout_ms", "接收超时"),
        ):
            if not _int_between(getattr(self, field_name), 200, 30000):
                raise ValueError(f"{label}必须填写 200–30000 毫秒")
        if not isinstance(self.stations, tuple):
            raise ValueError("stations 必须是元组")

    @property
    def endpoint(self) -> str:
        return f"{self.host} · 状态 {self.status_port} / 导航 {self.navigation_port}"


def parse_agv_connection(data: dict, base: AgvConfig | None = None) -> AgvConfig:
    fallback = base or AgvConfig()
    host = data.get("host")
    if not isinstance(host, str):
        raise ValueError("请填写有效的 AGV IPv4 地址")
    values = {
        "host": host.strip(),
        "status_port": data.get("status_port", fallback.status_port),
        "control_port": data.get("control_port", fallback.control_port),
        "navigation_port": data.get("navigation_port", fallback.navigation_port),
        "config_port": data.get("config_port", fallback.config_port),
        "operation_port": data.get("operation_port", fallback.operation_port),
        "connect_timeout_ms": data.get("connect_timeout_ms", fallback.connect_timeout_ms),
        "send_timeout_ms": data.get("send_timeout_ms", fallback.send_timeout_ms),
        "recv_timeout_ms": data.get("recv_timeout_ms", fallback.recv_timeout_ms),
        "stations": (
            parse_station_list(data.get("stations"))
            if "stations" in data
            else fallback.stations
        ),
    }
    return AgvConfig(**values)


def parse_agv_settings(data: dict, current: AgvConfig) -> AgvConfig:
    if "host" in data and str(data["host"]).strip() != current.host:
        raise ValueError("请先断开连接再修改 AGV IP")
    for field_name in (
        "status_port",
        "control_port",
        "navigation_port",
        "config_port",
        "operation_port",
    ):
        if field_name in data and data[field_name] != getattr(current, field_name):
            raise ValueError("请先断开连接再修改 AGV 端口")
    stations = (
        parse_station_list(data.get("stations"))
        if "stations" in data
        else current.stations
    )
    return AgvConfig(
        host=current.host,
        status_port=current.status_port,
        control_port=current.control_port,
        navigation_port=current.navigation_port,
        config_port=current.config_port,
        operation_port=current.operation_port,
        connect_timeout_ms=current.connect_timeout_ms,
        send_timeout_ms=current.send_timeout_ms,
        recv_timeout_ms=current.recv_timeout_ms,
        stations=stations,
    )


def load_agv_config(path: Path) -> AgvConfig:
    with path.open("rb") as file:
        data = tomllib.load(file)
    allowed = {
        "host",
        "status_port",
        "control_port",
        "navigation_port",
        "config_port",
        "operation_port",
        "connect_timeout_ms",
        "send_timeout_ms",
        "recv_timeout_ms",
        "stations",
    }
    if data.keys() - allowed:
        raise ValueError(f"未知 AGV 配置项：{', '.join(sorted(data.keys() - allowed))}")
    return parse_agv_connection(data)


@dataclass(frozen=True)
class AgvStatus:
    info: dict
    pose: dict
    battery: dict
    emergency: dict
    block: dict
    navigation: dict
    task: dict
    speed: dict
    location_status: int
    location_status_text: str


def _error_text(error: Exception) -> str:
    return str(error).partition("\n")[0][:180] or type(error).__name__


def _battery_percent(level: float) -> float:
    if not math.isfinite(level):
        return 0.0
    if 0.0 <= level <= 1.0:
        return round(level * 100.0, 1)
    return round(level, 1)


def _format_info(info) -> dict:
    return {
        "amr_id": getattr(info, "amr_id", "") or "",
        "amr_name": getattr(info, "amr_name", "") or "",
        "amr_model_name": getattr(info, "amr_model_name", "") or "",
        "robokit_version": getattr(info, "robokit_version", "") or "",
        "current_map": getattr(info, "current_map", "") or "",
        "amr_note": getattr(info, "amr_note", "") or "",
    }


def _format_pose(pose) -> dict:
    angle = float(pose.angle)
    return {
        "x": round(float(pose.x), 4),
        "y": round(float(pose.y), 4),
        "angle": round(angle, 4),
        "angle_deg": round(math.degrees(angle), 1),
        "confidence": round(float(pose.confidence), 4),
        "localization_method": int(pose.localization_method),
        "current_station": str(pose.current_station or ""),
        "last_station": str(pose.last_station or ""),
    }


def _format_battery(battery) -> dict:
    level = float(battery.battery_level)
    return {
        "battery_level": round(level, 4),
        "battery_percent": _battery_percent(level),
        "voltage": round(float(battery.voltage), 3),
        "current": round(float(battery.current), 3),
        "battery_temp": round(float(battery.battery_temp), 1),
        "battery_cycle": int(battery.battery_cycle),
        "charging": bool(battery.charging),
        "manual_charge": bool(battery.manual_charge),
        "auto_charge": bool(battery.auto_charge),
    }


def _format_emergency(emergency) -> dict:
    physical = bool(emergency.emergency)
    driver = bool(emergency.driver_emc)
    soft = bool(emergency.soft_emc)
    return {
        "emergency": physical,
        "driver_emc": driver,
        "soft_emc": soft,
        "electric": bool(emergency.electric),
        "active": physical or driver or soft,
    }


def _format_block(block) -> dict:
    reason = int(block.block_reason)
    return {
        "blocked": bool(block.blocked),
        "block_reason": reason,
        "block_reason_text": _BLOCK_REASON_LABELS.get(reason, f"原因码 {reason}")
        if reason >= 0
        else "",
        "block_id": int(block.block_id),
        "slowed": bool(block.slowed),
        "slow_reason": int(block.slow_reason),
    }


def _format_navigation(navigation) -> dict:
    code = int(navigation.task_status)
    return {
        "task_status": code,
        "task_status_text": _NAV_STATUS_LABELS.get(code, f"状态码 {code}"),
        "task_type": int(navigation.task_type),
        "target_id": str(navigation.target_id or ""),
        "finished_path": [str(item) for item in navigation.finished_path],
        "unfinished_path": [str(item) for item in navigation.unfinished_path],
    }


def _format_task(task) -> dict:
    return {
        "percentage": round(float(task.percentage), 1),
        "distance": round(float(task.distance), 3),
        "closest_target": str(task.closest_target or ""),
        "source_name": str(task.source_name or ""),
        "target_name": str(task.target_name or ""),
        "info": str(task.info or ""),
    }


def _format_speed(speed) -> dict:
    return {
        "vx": round(float(speed.vx), 3),
        "vy": round(float(speed.vy), 3),
        "w": round(float(speed.w), 3),
        "is_stop": bool(speed.is_stop),
    }


class AgvController:
    def __init__(self, config: AgvConfig, *, client_factory=None):
        self.config = config
        self._lock = Lock()
        self._client = None
        self._cached_info: dict | None = None
        self._client_factory = client_factory

    @property
    def session_open(self) -> bool:
        client = self._client
        if client is None:
            return False
        try:
            return bool(client.is_connected())
        except Exception:
            return False

    def _build_client(self, config: AgvConfig):
        if self._client_factory is not None:
            return self._client_factory(config)
        sdk = _require_sdk()
        options = sdk.SeerAmrOptions()
        options.host = config.host
        options.auto_connect = False
        options.auto_reconnect = False
        options.ports.status_port = config.status_port
        options.ports.control_port = config.control_port
        options.ports.navigation_port = config.navigation_port
        options.ports.config_port = config.config_port
        options.ports.operation_port = config.operation_port
        options.time_out.connect_timeout_ms = config.connect_timeout_ms
        options.time_out.send_timeout_ms = config.send_timeout_ms
        options.time_out.recv_timeout_ms = config.recv_timeout_ms
        return sdk.SeerAmrClient(options)

    def _is_robot_rejection(self, exc: Exception) -> bool:
        return _flexiv_amr is not None and isinstance(exc, _flexiv_amr.AmrRobotError)

    def _safe_disconnect(self, client) -> None:
        if client is None:
            return
        try:
            client.disconnect()
        except Exception:
            pass

    def _read_snapshot(self, client, *, refresh_info: bool = False) -> AgvStatus:
        try:
            if refresh_info or self._cached_info is None:
                self._cached_info = _format_info(client.get_amr_info())
            pose = _format_pose(client.get_amr_pose())
            battery = _format_battery(client.get_battery_status())
            emergency = _format_emergency(client.get_emergency_status())
            block = _format_block(client.get_block_status())
            navigation = _format_navigation(client.get_navigation_status())
            task = _format_task(client.get_task_status())
            speed = _format_speed(client.get_amr_speed())
            location_status = int(client.get_location_status())
        except Exception as exc:
            if not self._is_robot_rejection(exc):
                self._safe_disconnect(client)
                if self._client is client:
                    self._client = None
            raise AgvError(f"读取 AGV 状态失败：{_error_text(exc)}") from exc

        return AgvStatus(
            info=dict(self._cached_info),
            pose=pose,
            battery=battery,
            emergency=emergency,
            block=block,
            navigation=navigation,
            task=task,
            speed=speed,
            location_status=location_status,
            location_status_text=_LOCATION_STATUS_LABELS.get(
                location_status, f"状态码 {location_status}"
            ),
        )

    def connect(self, config: AgvConfig | None = None) -> AgvStatus:
        if not self._lock.acquire(blocking=False):
            raise AgvRejected("已有 AGV 操作进行中")
        try:
            selected = config or self.config
            current = self.config
            same_transport = (
                selected.host,
                selected.status_port,
                selected.control_port,
                selected.navigation_port,
                selected.config_port,
                selected.operation_port,
                selected.connect_timeout_ms,
                selected.send_timeout_ms,
                selected.recv_timeout_ms,
            ) == (
                current.host,
                current.status_port,
                current.control_port,
                current.navigation_port,
                current.config_port,
                current.operation_port,
                current.connect_timeout_ms,
                current.send_timeout_ms,
                current.recv_timeout_ms,
            )
            client = self._client
            reused = same_transport and client is not None and self.session_open
            if not reused:
                if client is not None:
                    self._safe_disconnect(client)
                    self._client = None
                self._cached_info = None
                client = self._build_client(selected)
                try:
                    client.connect()
                except Exception as exc:
                    self._safe_disconnect(client)
                    raise AgvError(
                        f"连接 AGV 失败（{selected.host}）：{_error_text(exc)}"
                    ) from exc
                self._client = client

            status = self._read_snapshot(client, refresh_info=True)
            self.config = selected
            return status
        finally:
            self._lock.release()

    def disconnect(self) -> None:
        with self._lock:
            self._safe_disconnect(self._client)
            self._client = None
            self._cached_info = None

    def update_settings(self, selected: AgvConfig) -> None:
        if not self._lock.acquire(blocking=False):
            raise AgvRejected("已有 AGV 操作进行中")
        try:
            current = self.config
            if (
                selected.host,
                selected.status_port,
                selected.control_port,
                selected.navigation_port,
                selected.config_port,
                selected.operation_port,
            ) != (
                current.host,
                current.status_port,
                current.control_port,
                current.navigation_port,
                current.config_port,
                current.operation_port,
            ):
                raise AgvRejected("修改 AGV IP 或端口请先断开并重新连接")
            self.config = selected
        finally:
            self._lock.release()

    def read_status(self) -> AgvStatus:
        if not self._lock.acquire(blocking=False):
            raise AgvRejected("已有 AGV 操作进行中")
        try:
            client = self._client
            if client is None or not self.session_open:
                raise AgvError("AGV 会话已断开，请重新连接")
            return self._read_snapshot(client, refresh_info=False)
        finally:
            self._lock.release()

    def _build_path_command(
        self,
        source_id: str,
        target_id: str,
        task_id: str,
        *,
        max_speed: float | None,
        angle: float | None,
        method: str | None,
    ):
        sdk = _require_sdk()
        command = sdk.SeerPathNaviCommand()
        command.source_id = source_id
        command.id = target_id
        command.task_id = task_id
        if max_speed is not None:
            command.max_speed = max_speed
        if angle is not None:
            command.angle = angle
        if method is not None:
            command.method = method
        return command

    def navigate(
        self,
        target_ids: list[str] | tuple[str, ...],
        *,
        source_id: str | None = None,
        max_speed: float | None = None,
        angle: float | None = None,
        method: str | None = None,
    ) -> dict:
        targets = parse_target_stations(list(target_ids) if isinstance(target_ids, tuple) else target_ids)
        cleaned_source: str | None = None
        if source_id is not None and source_id != "":
            cleaned_source = _validate_station_name(source_id, "起始站点 ID")
        validate_navigation_options(max_speed, angle, method)
        max_speed = float(max_speed) if max_speed is not None else None
        angle = float(angle) if angle is not None else None
        method = method or None

        if not self._lock.acquire(blocking=False):
            raise AgvRejected("已有 AGV 操作进行中")
        try:
            client = self._client
            if client is None or not self.session_open:
                raise AgvError("AGV 会话已断开，请先连接 AGV")

            try:
                emergency = _format_emergency(client.get_emergency_status())
                block = _format_block(client.get_block_status())
                pose = _format_pose(client.get_amr_pose())
            except Exception as exc:
                if not self._is_robot_rejection(exc):
                    self._safe_disconnect(client)
                    self._client = None
                raise AgvError(f"导航前检查 AGV 状态失败：{_error_text(exc)}") from exc

            if emergency["active"]:
                raise AgvRejected("AGV 急停已激活，拒绝发送站点导航指令")

            warnings: list[str] = []
            if block["blocked"]:
                detail = block["block_reason_text"] or "未知原因"
                warnings.append(f"车辆当前处于避障受阻状态（{detail}）")

            effective_source = (
                cleaned_source or pose["current_station"] or "SELF_POSITION"
            )
            stamp = time.time_ns()
            commands = []
            task_ids: list[str] = []
            current_source = effective_source
            for index, target in enumerate(targets):
                task_id = f"mddriver_nav_{stamp}_{index}"
                task_ids.append(task_id)
                commands.append(
                    self._build_path_command(
                        current_source,
                        target,
                        task_id,
                        max_speed=max_speed,
                        angle=angle if index == len(targets) - 1 else None,
                        method=method,
                    )
                )
                current_source = target

            try:
                if len(commands) == 1:
                    mode = "fixed_path"
                    accepted = bool(client.execute_fixed_path_navigation(commands[0]))
                else:
                    mode = "specified_path"
                    accepted = bool(client.execute_specified_path_navigation(commands))
            except Exception as exc:
                if self._is_robot_rejection(exc):
                    raise AgvRejected(
                        f"AGV 拒绝站点导航请求：{_error_text(exc)}"
                    ) from exc
                self._safe_disconnect(client)
                self._client = None
                raise AgvDispatchUnknown(
                    f"发送 AGV 站点导航指令失败：{_error_text(exc)}"
                ) from exc

            if not accepted:
                raise AgvRejected(
                    "AGV 拒绝了站点导航指令，请核对站点 ID 与当前地图路径"
                )

            status_dict: dict | None = None
            try:
                status_dict = asdict(self._read_snapshot(client, refresh_info=False))
            except AgvError as exc:
                warnings.append(f"指令已下发，但后续状态读取失败：{_error_text(exc)}")
            route_text = " → ".join((effective_source, *targets))
            api_label = (
                "API 3051 固定路径导航"
                if mode == "fixed_path"
                else "API 3066 指定路径导航"
            )
            return {
                "ok": True,
                "outcome": "dispatched",
                "mode": mode,
                "api_label": api_label,
                "source_id": effective_source,
                "target_ids": list(targets),
                "task_ids": task_ids,
                "warnings": warnings,
                "message": f"已下发{api_label}：{route_text}。",
                "status": status_dict,
            }
        finally:
            self._lock.release()

    def control_navigation(self, action: str) -> dict:
        actions = {
            "pause": ("暂停导航", lambda c: c.pause_navigation()),
            "resume": ("恢复导航", lambda c: c.resume_navigation()),
            "cancel": ("取消导航", lambda c: c.cancel_navigation()),
            "clear_errors": ("清除错误", lambda c: c.clear_errors()),
        }
        if not isinstance(action, str) or action not in actions:
            raise ValueError("不支持的 AGV 控制动作")
        label, invoker = actions[action]

        if not self._lock.acquire(blocking=False):
            raise AgvRejected("已有 AGV 操作进行中")
        try:
            client = self._client
            if client is None or not self.session_open:
                raise AgvError("AGV 会话已断开，请先连接 AGV")
            try:
                accepted = bool(invoker(client))
            except Exception as exc:
                if self._is_robot_rejection(exc):
                    raise AgvRejected(f"AGV 拒绝{label}：{_error_text(exc)}") from exc
                self._safe_disconnect(client)
                self._client = None
                raise AgvError(f"执行 AGV {label}失败：{_error_text(exc)}") from exc
            if not accepted:
                raise AgvRejected(f"AGV 拒绝了{label}指令")
            status_dict: dict | None = None
            try:
                status_dict = asdict(self._read_snapshot(client, refresh_info=False))
            except AgvError:
                pass
            return {
                "ok": True,
                "outcome": "completed",
                "action": action,
                "message": f"已执行：{label}。",
                "status": status_dict,
            }
        finally:
            self._lock.release()
