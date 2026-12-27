"""OpenAPI documentation models for the flow API (`/api/*`).

The routes themselves keep their hand-written strict validation (type checks, 8192-byte limit, 400/415 replies);
these models only describe the same fields so `/docs` shows every parameter, constraint and a ready example.
Request models contain no nested models, so each schema can be inlined into its operation.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .programs import PROGRAM_SHORTCUTS, PROGRAMS


class Doc(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Reply(BaseModel):
    model_config = ConfigDict(extra="allow")


def request_body(model: type[BaseModel]) -> dict[str, Any]:
    """The OpenAPI `requestBody` for a request model, with its first example prefilled for Try it out."""
    schema = model.model_json_schema()
    assert "$defs" not in schema, model.__name__
    content: dict[str, Any] = {"schema": schema}
    if schema.get("examples"):
        content["example"] = schema["examples"][0]
    return {"required": True, "content": {"application/json": content}}


# ---------------------------------------------------------------------------------------------- query parameters
def _query(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "in": "query", "required": False, "description": description, "schema": schema}


STATUS_QUERY = [
    _query("poll", "传 1 表示轮询：一秒内共享上一次采样（须与 include_plan_id、connection_id 同时传）。", {"enum": [1]}),
    _query("include_plan_id", "1 返回含 plan_id 的完整反馈，0 去掉输出整数区（轮询时必填）。", {"enum": [0, 1]}),
    _query("connection_id", "机械臂配置的当前 connection_id；版本不一致返回 409（轮询时必填）。", {"type": "integer", "minimum": 0}),
]  # fmt: skip
AGV_STATUS_QUERY = [
    _query("poll", "传 1 表示轮询：一秒内共享上一次采样（须与 connection_id 同时传）。", {"enum": [1]}),
    _query("connection_id", "AGV 配置的当前 connection_id；版本不一致返回 409（轮询时必填）。", {"type": "integer", "minimum": 0}),
]  # fmt: skip

ConnectionId = Field(..., ge=0, description="设备配置返回的当前 connection_id；版本不一致返回 409。")
Confirmed = Field(..., description="必须为 true：确认现场允许执行。")
Bits = "位号映射，值为 0–255 的整数，位号不可重复。"


# ---------------------------------------------------------------------------------------------- robot requests
class RobotConnectionRequest(Doc):
    """建立机械臂 Modbus TCP 连接或切换地址（已连接时须先断开才能换地址）。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 101, "host": "192.168.0.144", "port": 502}]}
    )
    connection_id: int = ConnectionId
    reconnect: bool = Field(False, description="同一地址也重新建立 TCP 会话。")
    host: str = Field(..., description="机械臂 IPv4 地址。")
    port: int = Field(502, ge=1, le=65535, description="Modbus TCP 端口。")
    unit_id: int | None = Field(None, ge=1, le=255, description="Unit ID。")
    plan_id: int | None = Field(None, ge=1, le=2147483647, description="方案 ID（IntIn0）。")
    route_index: int | None = Field(None, ge=2, le=15, description="路由变量编号（IntIn2–15）。")
    exclusive_control_word: bool | None = Field(None, description="确认启动控制字由本服务独占。")
    inputs: dict[str, int] | None = Field(
        None, description=f"远程输入绑定：start、allow_move、validate、motor_on、clear_error、pause、stop。{Bits}"
    )
    outputs: dict[str, int] | None = Field(
        None, description=f"远程输出绑定：safety_ok、remote、request、running、paused、fault、motor。{Bits}"
    )
    include_plan_id: bool = Field(True, description="响应中的状态是否包含 plan_id。")


class RobotSettingsRequest(Doc):
    """热更新机械臂运行参数，不中断 TCP 会话（不可改 host / port）。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 101, "exclusive_control_word": True}]}
    )
    connection_id: int = ConnectionId
    host: str | None = Field(None, description="只能等于当前 IP。")
    port: int | None = Field(None, description="只能等于当前端口。")
    unit_id: int | None = Field(None, ge=1, le=255)
    plan_id: int | None = Field(None, ge=1, le=2147483647)
    route_index: int | None = Field(None, ge=2, le=15)
    exclusive_control_word: bool | None = Field(None, description="确认启动控制字由本服务独占。")
    inputs: dict[str, int] | None = Field(None, description=Bits)
    outputs: dict[str, int] | None = Field(None, description=Bits)
    include_plan_id: bool = True


class DisconnectRequest(Doc):
    """断开设备会话（机械臂或 AGV，按路径区分）。"""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"connection_id": 101}]})
    connection_id: int = ConnectionId


class SaveEndpointRequest(DisconnectRequest):
    """将已连接设备的地址和端口写入启动配置。"""


class RobotDirectStartRequest(Doc):
    """按路由值直接启动机械臂（仅非流程模式）。route_value 与 routes 二选一。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 101, "confirmed": True, "route_value": 3}]}
    )
    connection_id: int = ConnectionId
    confirmed: bool = Confirmed
    route_value: int | None = Field(None, ge=-2147483648, le=2147483647, description="有符号 32 位路由值。")
    routes: list[dict[str, Any]] | None = Field(
        None, description="多条写入项，每项含 type（int/bool/float）、index 或 address、value，最多 32 条。"
    )


class RobotWriteRequest(Doc):
    """向单个 IntIn / BitIn / FloatIn 写值（仅非流程模式）。index 与 address 至少给一个。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 101, "type": "int", "index": 3, "value": 1}]}
    )
    connection_id: int = ConnectionId
    type: Literal["int", "bool", "float"] = Field(..., description="数据类型。")
    index: int | None = Field(None, description="通道编号：int 0–15、bool 0–255、float 0–31。")
    address: int | None = Field(None, description="Modbus 地址，与 index 同时给出时须一致。")
    value: int | bool | float = Field(..., description="int 为有符号 32 位，bool 为布尔，float 为有限 32 位浮点。")
    label: str | None = Field(None, max_length=40, description="备注名称。")


PROGRAM_INT2 = (
    "程序 2：0 关机 / 1 开机（默认 1）；程序 3、7、10：1–18；程序 4、5、8、9：标准盘 1–11；"
    "程序 6：1–3；程序 11：1–2；程序 13、14：水盘 12–18。程序 15–17 不使用 int2。"
)


class ProgramStartRequest(Doc):
    """联锁下发机械臂程序：按需先 IDLE 并导航到程序所需站点，再启动。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"connection_id": 101, "confirmed": True, "program_id": 3, "int2": 2}]},
    )
    connection_id: int = ConnectionId
    confirmed: bool = Confirmed
    program_id: int = Field(
        ...,
        ge=1,
        le=max(PROGRAMS),
        description="程序 ID：1 IDLE、2 电源、3–11 取放盘、12 视觉拍照、13 放水盘到 Stage、14 从 Stage 取水盘、15 电机装配、16 导轨装配、17 背板锁付。",
    )
    int2: int | None = Field(None, description=PROGRAM_INT2)
    int3: int | None = Field(None, description="程序 12：1 开关机拍照（默认）/ 2 stage 放入检测。")
    force_calibration: bool = Field(False, description="强制本次启动写 BitIn12=true（力控标定）。")


class RobotControlRequest(Doc):
    """暂停、继续、停止、清错或设置速度倍率。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"connection_id": 101, "confirmed": True, "action": "set_speed", "speed": 35}]},
    )
    connection_id: int = ConnectionId
    confirmed: bool = Confirmed
    action: Literal["pause", "resume", "stop", "clear_errors", "set_speed"] = Field(..., description="控制动作。")
    speed: int | None = Field(None, ge=1, le=100, description="仅 set_speed：速度倍率百分比。")


# ---------------------------------------------------------------------------------------------- AGV requests
class AgvConnectionRequest(Doc):
    """建立 AGV（SEER）5 通道连接或切换地址。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 102, "host": "192.168.0.145"}]}
    )
    connection_id: int = ConnectionId
    reconnect: bool = Field(False, description="同一地址也重新建立 TCP 会话。")
    host: str = Field(..., description="AGV IPv4 地址。")
    status_port: int = Field(19204, ge=1, le=65535)
    control_port: int = Field(19205, ge=1, le=65535)
    navigation_port: int = Field(19206, ge=1, le=65535)
    config_port: int = Field(19207, ge=1, le=65535)
    operation_port: int = Field(19210, ge=1, le=65535)
    connect_timeout_ms: int = Field(3000, ge=200, le=30000)
    send_timeout_ms: int = Field(3000, ge=200, le=30000)
    recv_timeout_ms: int = Field(3000, ge=200, le=30000)
    stations: list[str] | None = Field(None, max_length=32, description="常用站点，每个 1–64 字符。")


class AgvSettingsRequest(Doc):
    """热更新 AGV 常用站点（不可改 IP 与端口）。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 102, "stations": ["LM1", "LM4", "LM6"]}]}
    )
    connection_id: int = ConnectionId
    stations: list[str] = Field(..., max_length=32, description="完整的常用站点列表。")


class AgvNavigateRequest(Doc):
    """站点导航：单站点用 SEER 3051，多站点用 3066；流程模式下先确认机械臂 IDLE。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"connection_id": 102, "confirmed": True, "target_ids": ["LM6"]}]},
    )
    connection_id: int = ConnectionId
    confirmed: bool = Confirmed
    target_ids: list[str] = Field(..., min_length=1, max_length=16, description="按行驶顺序排列的目标站点。")
    source_id: str | None = Field(None, description="起始站点；须与车辆当前站点一致，省略则用当前站点。")
    max_speed: float | None = Field(None, ge=0.05, le=3.0, description="最大线速度 m/s。")
    angle: float | None = Field(None, ge=-6.283185307179586, le=6.283185307179586, description="末站目标朝向 rad。")
    method: Literal["forward", "backward"] | None = Field(None, description="行驶方向。")


class AgvControlRequest(Doc):
    """AGV 导航控制。"""

    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"connection_id": 102, "action": "pause"}]}
    )
    connection_id: int = ConnectionId
    action: Literal["pause", "resume", "cancel", "clear_errors"] = Field(..., description="控制动作。")


# ---------------------------------------------------------------------------------------------- task queue requests
class CurrentStationTaskRequest(Doc):
    """提交路径指定的LM1 装配程序。沿用队列、设备联锁和标定逻辑，不写 IntIn2 或 IntIn3。"""

    model_config = ConfigDict(json_schema_extra={"examples": [{"confirmed": True, "request_id": "work-001"}]})
    confirmed: bool = Confirmed
    request_id: str | None = Field(None, min_length=1, max_length=128, description="幂等重试 ID。")
    callback_url: str | None = Field(None, description="可选，必须与服务端回调地址白名单完全匹配。")
    force_calibration: bool = Field(False, description="强制力控标定。")


TaskKind = Literal["program", "home", "go_lm1", "go_lm2", "navigate", "vision"]


class QueueTaskSubmitRequest(Doc):
    """登记一条队列任务。go_lm1 停稳后直接导航。go_lm2 跨站时先执行回原程序 18，确认结束后再导航。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"kind": "program", "confirmed": True, "program_id": 3, "int2": 2}]},
    )
    kind: TaskKind = Field(..., description="任务类型。")
    confirmed: bool = Confirmed
    request_id: str | None = Field(None, min_length=1, max_length=128, description="幂等重试 ID。")
    callback_url: str | None = Field(None, description="可选，必须与服务端回调地址白名单完全匹配。")
    program_id: int | None = Field(
        None, ge=1, le=max(PROGRAMS), description="program / vision：程序 ID（vision 为 11 或 12）。"
    )
    int2: int | None = Field(None, description=PROGRAM_INT2)
    int3: int | None = Field(None, description="程序 12：1 或 2。")
    force_calibration: bool | None = Field(None, description="强制力控标定。")
    target_ids: list[str] | None = Field(None, min_length=1, max_length=16, description="navigate：目标站点。")
    source_id: str | None = Field(None, description="navigate：起始站点。")
    max_speed: float | None = Field(None, ge=0.05, le=3.0, description="navigate：最大线速度 m/s。")
    angle: float | None = Field(None, description="navigate：末站朝向 rad（±2π）。")
    method: Literal["forward", "backward"] | None = Field(None, description="navigate：行驶方向。")
    power_int2: int | None = Field(None, description="vision：开关机重试时程序 2 的参数，1 开机 / 0 关机。")
    max_attempts: int | None = Field(None, ge=1, le=10, description="vision：最大重试次数。")
    max_reshoots: int | None = Field(None, ge=0, le=10, description="vision：原地重拍上限。")
    decision_timeout_sec: float | None = Field(None, ge=1, le=600, description="vision：等待判定时限。")
    trigger_timeout_sec: float | None = Field(None, ge=5, le=600, description="vision：等待到位信号时限。")
    duration_sec: float | None = Field(None, ge=0.2, le=10, description="vision：每次抓拍时长。")
    pre_roll_sec: float | None = Field(None, ge=0, le=3, description="vision：触发前缓存时长。")
    max_frames: int | None = Field(None, ge=1, le=300, description="vision：每次抓拍最多帧数。")
    pulse_seconds: float | None = Field(None, ge=0.05, le=5, description="vision：BitIn20/21 保持时间。")


class TaskReorderRequest(Doc):
    """调整等待任务顺序。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"expected_order": ["id-A", "id-B"], "task_ids": ["id-B", "id-A"]}]},
    )
    expected_order: list[str] = Field(..., description="读取时的完整等待顺序；队列已变化返回 409。")
    task_ids: list[str] = Field(..., description="调整后的完整等待顺序。")


class TaskCancelRequest(Doc):
    """取消一条等待中的任务。"""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"task_id": "id-A"}]})
    task_id: str = Field(..., description="等待中任务的 ID。")


class EmptyObjectRequest(Doc):
    """不需要任何字段，传 {}。"""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{}]})


class TaskRecoverRequest(Doc):
    """现场核对后取消所有等待任务并恢复控制。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"confirmed": True, "connection_id": 101, "agv_connection_id": 102, "expected_order": []}]
        },
    )
    confirmed: bool = Field(..., description="必须为 true：已核对设备与盘的位置。")
    connection_id: int = ConnectionId
    agv_connection_id: int = Field(..., ge=0, description="AGV 配置的当前 connection_id。")
    expected_order: list[str] = Field(..., description="GET /api/tasks 返回的完整等待 ID 顺序，空队列传 []。")


class PreviewStateRequest(Doc):
    """开关人工视频预览。"""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"enabled": True}]})
    enabled: bool = Field(..., description="true 开启，false 关闭。")


# ---------------------------------------------------------------------------------------------- GET responses
class HealthResponse(Reply):
    ok: bool
    mode: str = Field(description="流程模式固定为 managed。")
    programs: str
    plates: str


class ProgramInfo(Reply):
    program_id: int
    name: str
    station: str | None = Field(description="程序所需站点。")
    requires_plate: bool
    capability: str | None
    int2_options: list[list[Any]] = Field(description="[[值, 名称], …]")
    int2_default: int | None
    int3_options: list[list[Any]]
    int3_default: int | None


class HomeInfo(Reply):
    kind: str
    name: str
    station: str


class ProgramsResponse(Reply):
    programs: list[ProgramInfo]
    home: HomeInfo | None = Field(None, description="仅流程模式返回。")
    station_tasks: list[HomeInfo] | None = Field(None, description="去 LM1、去 LM2，仅流程模式返回。")


class PlateInfo(Reply):
    int2: int
    name: str | None
    long_edge_flip: bool
    short_edge_flip: bool
    rz_rotation: bool
    water: bool
    standard: bool
    button: bool | None
    note: str | None


class PlatesResponse(Reply):
    plates: list[PlateInfo]


class StartupFailure(Reply):
    trace: str
    program_id: int
    stage: str
    elapsed_ms: int
    before_id: int | None
    start_acknowledged: bool | None = Field(description="启动位置位的写应答。null 表示未发送，不能据此判断程序已运行。")
    last: dict[str, int | bool | None] | None = Field(description="本次启动期间最后一次有效反馈，并非实时状态。")


class RobotConfigResponse(Reply):
    connection_id: int
    can_configure: bool
    can_save_endpoint: bool
    can_reconfigure: bool
    mode: str
    session_connected: bool
    supports_register_io: bool
    supports_status_poll: bool
    status_register_count: int
    supports_coil_status: bool
    supports_single_coil_control: bool
    endpoint: str
    host: str
    port: int
    unit_id: int
    plan_id: int
    input_int_base: int
    route_index: int
    route_address: int
    inputs: dict[str, int | None]
    outputs: dict[str, int | None]
    control_addresses: Any
    exclusive_control_word: bool
    start_allowed: bool
    manual_write_allowed: bool
    blocked_reason: str | None
    control_locked: bool = Field(False, description="操作结果未知时锁定后续启动，单独恢复调度无法解除。")
    startup_failure: StartupFailure | None = Field(None, description="当前控制锁对应的启动诊断。核对并恢复控制后清除。")
    program_api: bool | None = Field(None, description="仅流程模式返回 true。")


class AgvConfigResponse(Reply):
    connection_id: int
    sdk_available: bool
    can_configure: bool
    can_save_endpoint: bool
    mode: str
    session_connected: bool
    supports_status_poll: bool
    endpoint: str
    host: str
    status_port: int
    control_port: int
    navigation_port: int
    config_port: int
    operation_port: int
    connect_timeout_ms: int
    send_timeout_ms: int
    recv_timeout_ms: int
    stations: list[str]
    blocked_reason: str | None


class RobotStatusResponse(Reply):
    ok: bool
    connection_id: int
    session_connected: bool
    skipped: bool | None = Field(None, description="轮询时本轮没有新采样。")
    status: dict[str, Any] | None = Field(
        None, description="机械臂反馈：plan_id、running、request、motor、registers 等。"
    )
    sampled_at: float | None = Field(None, description="采样时间，Unix 秒。")


class AgvStatusResponse(Reply):
    ok: bool
    connection_id: int
    session_connected: bool
    skipped: bool | None = Field(None, description="轮询时本轮没有新采样。")
    status: dict[str, Any] | None = Field(
        None, description="AGV 反馈：info、pose、battery、emergency、navigation、speed 等。"
    )
    sampled_at: float | None = Field(None, description="采样时间，Unix 秒。")


class TaskReportInfo(Reply):
    path: str
    message: str
    http_status: int | None = Field(description="处理中为 null。")
    outcome: str | None


class CurrentTaskResponse(Reply):
    task: TaskReportInfo | None


class QueuedTaskView(Reply):
    id: str
    kind: TaskKind
    parameters: dict[str, Any]
    state: Literal["queued", "running", "completed", "failed", "unknown", "cancelled"]
    message: str


class TighteningAttempt(Reply):
    point: int = Field(description="螺钉序号，从 1 开始。")
    seq: int = Field(description="本轮拧紧尝试顺序，含重试。")
    ok: bool
    result: str
    torque: float | None = Field(description="拧紧结束时实测扭矩，N·m。")
    target: float | None = Field(description="目标扭矩，N·m。")
    angle: float | None


class JobDriverView(Reply):
    enabled: bool
    status: str
    busy: bool | None
    uncertain: bool | None
    phase: str = Field(description="E350 握手阶段。")
    action: str | None
    note: str
    latest: TighteningAttempt | None = Field(description="本轮最近一次关联的自动拧紧结果。")


class JobProgressView(Reply):
    task_id: str | None
    program_id: Literal[15, 16, 17]
    target_torque: float = Field(description="本程序自动拧紧目标扭矩，单位 N·m。")
    phase: Literal["waiting", "running", "paused", "attention", "stale", "finishing", "completed", "unknown"]
    note: str
    elapsed: int = Field(description="本轮已用秒数。")
    first_output: int = Field(description="该程序首个 IntOut 编号。")
    address: int = Field(description="首个 HR 十进制零基地址。")
    io: list[int] | None = Field(description="原始点值，按 IntOut 编号递增。")
    labels: list[str]
    part: str
    part_state: int | None
    screw: int | None = Field(description="机器人钉号，从 0 开始。")
    point: int | None = Field(description="螺钉序号，从 1 开始。")
    total: int
    action: str
    action_index: int | None = Field(description="统一的螺钉动作索引 0–3。背板原始动作码 1–4 见 io。")
    calibration: Literal["unknown", "initializing", "calibrating", "completed", "skipped"]
    calibration_required: bool | None = Field(description="本轮下发的 BitIn12，旁路监视时未知。")
    driver: JobDriverView | None
    attempts: list[TighteningAttempt] = Field(description="本轮已关联的 E350 自动拧紧记录，含重试。")
    finished: list[int] = Field(description="已拧完的序号，从 1 开始。")
    passed: list[int] = Field(description="已核对合格的序号，从 1 开始。")


class IoSample(Reply):
    sampled_at: float
    plan_id: int | None
    running: bool
    paused: bool
    fault: bool
    remote: bool
    safety_ok: bool
    outputs: dict[str, int] = Field(description="IntOut7–14 的有符号原始值，空闲时也保留。")


class JobProgressResponse(Reply):
    enabled: bool
    job_progress: JobProgressView | None
    read_only: bool = False
    connected: bool | None = None
    sample: IoSample | None = Field(None, description="监视页的最近一次稳定采样。离线或过期时为空。")


class JobProgressDemo(Reply):
    simulated: Literal[True]
    frames: list[JobProgressView]


class TaskQueueResponse(Reply):
    job_progress: JobProgressView | None = Field(None, description="启用 --job-progress 后返回本轮或最近一轮作业进度。")
    paused: bool
    pause_reason: str | None
    active: QueuedTaskView | None
    pending: list[QueuedTaskView]
    history: list[QueuedTaskView]


class TaskItemResponse(Reply):
    job_progress: JobProgressView | None = None
    task: QueuedTaskView
    paused: bool
    pause_reason: str | None


class PreviewStateResponse(Reply):
    ok: bool
    enabled: bool
    viewers: int
    cameras_online: int
    cameras_available: bool


GET_MODELS: dict[str, type[BaseModel]] = {
    "/api/health": HealthResponse,
    "/api/programs": ProgramsResponse,
    "/api/plates": PlatesResponse,
    "/api/config": RobotConfigResponse,
    "/api/status": RobotStatusResponse,
    "/api/agv/config": AgvConfigResponse,
    "/api/agv/status": AgvStatusResponse,
    "/api/tasks/current": CurrentTaskResponse,
    "/api/tasks": TaskQueueResponse,
    "/api/tasks/{task_id}": TaskItemResponse,
    "/api/preview/state": PreviewStateResponse,
}

POST_MODELS: dict[str, tuple[type[BaseModel], int]] = {
    "/api/connection": (RobotConnectionRequest, 200),
    "/api/settings": (RobotSettingsRequest, 200),
    "/api/connection/save": (SaveEndpointRequest, 200),
    "/api/disconnect": (DisconnectRequest, 200),
    "/api/start": (RobotDirectStartRequest, 200),
    "/api/write": (RobotWriteRequest, 200),
    "/api/programs/start": (ProgramStartRequest, 200),
    "/api/robot/control": (RobotControlRequest, 200),
    "/api/agv/connection": (AgvConnectionRequest, 200),
    "/api/agv/settings": (AgvSettingsRequest, 200),
    "/api/agv/connection/save": (SaveEndpointRequest, 200),
    "/api/agv/disconnect": (DisconnectRequest, 200),
    "/api/agv/navigate": (AgvNavigateRequest, 200),
    "/api/agv/control": (AgvControlRequest, 200),
    "/api/tasks": (QueueTaskSubmitRequest, 202),
    **dict.fromkeys(PROGRAM_SHORTCUTS, (CurrentStationTaskRequest, 202)),
    "/api/tasks/reorder": (TaskReorderRequest, 200),
    "/api/tasks/cancel": (TaskCancelRequest, 200),
    "/api/tasks/pause": (EmptyObjectRequest, 200),
    "/api/tasks/resume": (EmptyObjectRequest, 200),
    "/api/tasks/recover": (TaskRecoverRequest, 200),
    "/api/preview/state": (PreviewStateRequest, 200),
}
