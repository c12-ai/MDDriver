# MDDriver 技术架构说明文档

## 1. 系统概述与设计目标

**MDDriver** 是面向 **Flexiv 机械臂（Modbus TCP · New GPIO Protocol v2.0）** 与 **SEER 移动底盘（Flexiv AMR SDK）** 的本机一体化 Web 控制台，主要用于测试与现场联调场景下的设备连接、实时状态遥测、机械臂安全启动握手以及 AGV 站点导航调用。

### 核心设计原则

1. **安全优先（Fail-Safe by Default）**：
   - 现场机械臂默认独占 HR4（`exclusive_control_word=true`），未绑定位允许清零。启动仍须通过操作确认和设备状态检查。固定配置的非托管服务需另加 `--enable-start`。
   - 传输层严格关闭自动重试（`retries=0`）与断线静默自动重连，避免网络抖动造成写指令重放或未知状态下的二次动作。
   - 机械臂进入启动关键阶段或写后失联时触发 `unknown` 结果并永久锁定当前进程（`blocked_reason`），强制人工核对现场后重启服务。
   - AGV 导航下发前自动校验物理急停、驱动急停与软急停状态，任一激活即拒绝下发移动指令。
2. **连接维护与运行参数解耦**：
   - 机械臂与 AGV 的 TCP 连接卡片均只维护底层网络会话（IP 与端口），连接建立后锁定地址与端口；方案 ID、路由变量编号、站号、I/O 位号、控制权限及 AGV 常用站点均可在保持 TCP 会话与 1 秒轮询的同时热更新。
3. **本机单进程、零前端构建依赖、局域网离线可运行**：
   - 后端基于 Python 3.11+ 的 **FastAPI + Uvicorn**（单端口、单进程；旧的标准库 `ThreadingHTTPServer` 与回环转发已移除）与 `pymodbus==3.11.4`；AGV 模块按需加载官方 `flexiv_amr` wheel（未安装时自动优雅降级，不影响机械臂控制）。
   - 前端为原生 HTML / CSS / ES2020 JavaScript（无外部 CDN、无打包工具、无 `innerHTML` 拼接），通过严格 CSP 与 `Host`/`Origin` 校验防护跨站攻击。

---

## 2. 总体系统架构

```mermaid
flowchart TB
    subgraph Browser["本机浏览器工作台 (http://127.0.0.1:8080)"]
        UI_Tab1["机械臂启动页签\nTCP连接 / 运行参数热更新 / 启动握手 / 状态面板"]
        UI_Tab2["AGV 站点控制页签\nTCP连接 / 常用站点管理 / 站点调用 / 遥测面板"]
        Poll["1s 定时轮询调度器\n(页签切换 & 页面隐藏自动暂停)"]
    end

    subgraph Server["MDDriver Python 服务 (FastAPI + Uvicorn · 单端口)"]
        HTTP["GuardMiddleware + 路由\nHost/Origin/网段校验 · JSON 限长 · CSP · /api/v1 CORS · SSE 事件流"]

        subgraph RobotDomain["机械臂控制域 (独立并发锁)"]
            R_Conn["Connection (递增 connection_id)\nFeedbackSample (1s 共享缓存)"]
            R_Ctrl["RobotController\n(6步启动状态机 / 热更新配置 / 安全锁定)"]
            R_Modbus["ModbusClient (_ShutdownTcpClient)\nretries=0 · 3s 建连缓冲 · 异常分级"]
        end

        subgraph AgvDomain["AGV 控制域 (独立并发锁)"]
            A_Conn["AgvConnection (递增 connection_id)\nFeedbackSample (1s 共享缓存)"]
            A_Ctrl["AgvController\n(状态聚合 / 急停互锁 / 3051&3066 导航)"]
            A_SDK["flexiv_amr.SeerAmrClient\n(C++ pybind11 扩展 · 5 通道 TCP)"]
        end
    end

    subgraph FieldDevices["现场设备 / 本机模拟器"]
        FlexivArm["Flexiv 机械臂控制器\nModbus TCP Slave (默认 502)"]
        SeerAgv["SEER AMR 移动底盘\n19204 状态 / 19205 控制 / 19206 导航\n19207 配置 / 19210 操作"]
    end

    UI_Tab1 <-->|"GET/POST /api/*"| HTTP
    UI_Tab2 <-->|"GET/POST /api/agv/*"| HTTP
    Poll -.->|"poll=1&connection_id=..."| HTTP

    HTTP --> R_Conn --> R_Ctrl --> R_Modbus
    HTTP --> A_Conn --> A_Ctrl --> A_SDK

    R_Modbus <-->|"FC03 读 HR 202-219\nFC10 写 HR 4-19 / 20-51"| FlexivArm
    A_SDK <-->|"SEER 二进制帧 (0x5A 0x01)"| SeerAgv
```

---

## 3. 代码目录与模块职责

```text
MDDriver/
├── pyproject.toml                 # 项目元数据与基础依赖（pymodbus 3.11.4）
├── uv.lock                        # 锁定基础依赖，便于跨平台拉取即用
├── robot.example.toml             # 机械臂固定配置示例（--robot-config）
├── agv.example.toml               # AGV 固定配置示例（--agv-config）
├── flexiv_modbusTcp-IO_v2.0.0_2026-05-11.xlsx  # 官方 v2.0.0 寄存器协议表
├── Modbus寄存器地址表.csv           # 由 v2.0.0 协议表展开的 942 行零基地址明细
├── mddriver/
│   ├── __main__.py                # CLI 入口（--port / --robot-config / --enable-start / --agv-config）
│   ├── config.py                  # v2.0.0 地址常量、RobotConfig/Inputs/Outputs 强校验与解析
│   ├── modbus.py                  # PyModbus TCP 封装（无重试、3s 缓冲、SHUT_RDWR、异常分级）
│   ├── robot.py                   # 机械臂会话管理、热更新参数与 6 步启动握手状态机
│   ├── agv.py                     # Flexiv AMR SDK (SEER) 封装、遥测格式化与站点导航控制
│   ├── web.py                     # MDDriverRuntime（共享设备状态、保活线程、事件发布）、DeviceService（机械臂/AGV/队列业务，按请求实例化）、WebServer（绑定端口的 Uvicorn 封装）
│   ├── api_fastapi.py             # FastAPI 应用：全部 /api/*、/api/v1/*、/preview*、页面与 SSE 事件流，GuardMiddleware 安全层
│   ├── webhooks.py               # 每个允许的目标各有一个后台发送线程，独立短连接和退避重试
│   ├── webhook_store.py          # SQLite 回调登记、序号、状态与重启恢复
│   ├── e350/                     # 电批 TCP 客户端、通信直启、机器人布尔握手、历史采集与查询
│   ├── events.py                  # EventBus：工作线程 → asyncio 订阅者的线程安全事件扇出（SSE 与异步长轮询）
│   ├── vision.py                  # 视觉握手（程序 11/12）、CaptureStore（条数 + 256 MiB 字节双上限）
│   ├── cameras.py                 # 奥比中光相机枢纽、预览开关、CameraHubProtocol
│   ├── task_queue.py              # 任务队列与调度
│   ├── execution.py / workflow.py # 车臂联锁执行与流程状态
│   ├── bitin_probe.py             # 独立 CLI 诊断工具：逐地址写线圈对照 Elements BitIn
│   └── static/
│       ├── index.html             # 双页签工作台页面结构
│       ├── styles.css             # 工业控制台视觉样式与响应式布局
│       └── app.js                 # 前端状态管理、热更新、轮询调度与交互渲染
└── tests/
    ├── modbus_peer.py             # 本机 Flexiv Modbus TCP 从站模拟器（FlexivSimulator）
    ├── seer_peer.py               # 本机 5 通道 SEER AMR 模拟器（SeerSimulator）
    ├── test_modbus_transport.py   # 传输层报文、超时断连、异常码复用会话测试
    ├── test_startup.py            # 6 步启动握手、互锁、写序、丢应答锁定测试
    ├── test_connection.py         # Web 连接/断连、1s 共享轮询、陈旧 ID、热更新测试
    ├── test_bitin_probe.py        # 线圈探测脉冲与安全中断复位测试
    └── test_agv.py                # AGV 配置、真实 SDK 遥测/3051/3066/急停互锁与 Web 测试
```

---

## 4. 机械臂 Modbus TCP 子系统架构

### 4.1 协议与地址空间（New GPIO Protocol v2.0）

严格遵循 `flexiv_modbusTcp-IO_v2.0.0_2026-05-11.xlsx` 的十进制零基保持寄存器映射，读写方向地址空间相互独立：

| 方向与功能码 | 数据区 | 保持寄存器范围 | 对应线圈 / 说明 |
| --- | --- | --- | --- |
| **T→O · 读 `FC03`** | Header / Reserved0 / Arm1 / 外轴 / Reserved1 / Arm2 | `0–201` | 设备信息、双臂关节与 TCP 遥测 |
| **T→O · 读 `FC03`** | **BitOut（256 路）** | **`202–217`** | FC01 线圈 `0–255`；`BitOutN` 位于 `HR[202 + N // 16]` 的 `bit (N % 16)` |
| **T→O · 读 `FC03`** | **IntOut（16 × int32）** | **`218–249`** | 工程 ID 回读 `IntOut0` 固定在 **`HR 218–219`**（低字在前，有符号 32 位） |
| **T→O · 读 `FC03`** | FloatOut（32 × float） / Reserved2 | `250–569` | 完整 TX 共 570 寄存器（1140 字节） |
| **O→T · 写 `FC10`** | BubDO 输出 / 输出掩码 | `0–1` / `2–3` | FC05/0F 线圈 `0–63`；**工作台严格不触碰此区域** |
| **O→T · 写 `FC10`** | **BitIn（256 路）** | **`4–19`** | FC05/0F 线圈 `64–319`；`BitInN` 位于 `HR[4 + N // 16]` 的 `bit (N % 16)` |
| **O→T · 写 `FC10`** | **IntIn（16 × int32）** | **`20–51`** | 固定 `INPUT_INT_BASE = 20`：`IntIn0`（工程 ID）在 `20–21`，`IntInN` 在 `20 + 2N`（路由编号 `2–15`） |
| **O→T · 写 `FC10`** | FloatIn（32 × float） / Reserved | `52–371` | 完整 RX 共 372 寄存器（744 字节） |

- **单事务状态采样**：每次连接、手动刷新、自动轮询与握手采样仅发送 **1 条 FC03 请求**：从 `HR 202` 连续读取 `18` 个字（`HR 202–219`），一次性覆盖全部 256 路 `BitOut` 与工程 ID `IntOut0`。
- **整字写策略**：由于 FC03 仅返回机器人输出（无法回读 PLC 输入字），`RobotController` 仅对配置中涉及的控制字（`HR 4–19` 内）进行整字组装与 FC10 写入，要求 `exclusive_control_word=true`。更换工作台上的机械臂地址后需重新确认独占。

### 4.2 传输层安全机制（`mddriver/modbus.py`）

- **建连后 3 秒静默等待**：`ModbusClient.__enter__` 在 TCP 建连成功后固定等待 `3.0s`（`_POST_CONNECT_DELAY_SECONDS`），匹配 Flexiv 控制器就绪时序；等待期间如被中断立即关闭 socket。
- **零重试与主动关断**：底层 `_ShutdownTcpClient` 继承自 `ModbusTcpClient`，配置 `retries=0`，并在 `close()` 中先调用 `socket.shutdown(SHUT_RDWR)` 以解除阻塞读。
- **两级错误区分**：
  - `ModbusResponseError`：收到功能码（`fn | 0x80`）与 `unit_id` 完整匹配的控制器异常应答——**保留当前 TCP 连接**，允许后续轮询或手动刷新继续复用。
  - `ModbusError`：超时、断流、长度或功能码/站号不匹配——**立即关闭 TCP 连接**，强制显式重新连接，绝不隐式重连。

### 4.3 机械臂 6 步启动握手时序（`mddriver/robot.py`）

遵循 Flexiv Elements V3.9 手册第 9.1.4.3 节流程，按状态机顺序执行：

```mermaid
sequenceDiagram
    participant UI as 工作台前端
    participant RC as RobotController
    participant PLC as Flexiv 控制器 (Modbus TCP)

    UI->>RC: POST /api/start (route_value, confirmed=true, connection_id)
    Note over RC: 步骤 1：检查远程状态
    RC->>PLC: FC03 读 HR 202–219
    PLC-->>RC: safety_ok=1, remote=1, paused=0, running=0

    Note over RC: 步骤 2：初始化控制字并清错
    RC->>PLC: FC10 写所有涉及控制字 = 0x0000
    RC->>PLC: FC10 置位 clear_error = 1
    loop 轮询至 fault == 0
        RC->>PLC: FC03 读 HR 202–219
    end
    RC->>PLC: FC10 复位 clear_error = 0

    Note over RC: 步骤 3：使能电机并等待程序请求
    opt motor == 0
        RC->>PLC: FC10 置位 motor_on = 1 → 等待 motor==1 → 复位 motor_on = 0
    end
    loop 轮询至 request == 1
        RC->>PLC: FC03 读 HR 202–219
    end

    Note over RC: 步骤 4：写入工程 ID 与路由值
    RC->>PLC: FC10 写 HR 20–21 (plan_id, 低字在前)
    RC->>PLC: FC10 写 HR 20+2*route_index (route_value, 有符号 int32)

    Note over RC: 步骤 5：确认工程 ID 回读
    Note over RC: 路由写入应答后至少 50 ms，复核程序请求
    RC->>PLC: FC10 置位 validate = 1
    Note over RC: 确认高电平至少 120 ms，已是目标 ID 时至少 200 ms
    loop 轮询至 IntOut0 (HR 218–219) == plan_id
        RC->>PLC: FC03 读 HR 202–219
    end
    RC->>PLC: FC10 复位 validate = 0
    Note over RC: 至少 80 ms，持续核对工程 ID、空闲与联锁状态

    Note over RC: 步骤 6：允许运动并启动
    RC->>PLC: FC03 复核状态与 IntOut0 == plan_id
    RC->>PLC: FC10 置位 allow_move = 1
    Note over RC: 至少 100 ms，启动前再次核对工程 ID、空闲与联锁状态
    Note over RC: 标记 start_attempted = True
    RC->>PLC: FC10 置位 start = 1
    loop 轮询至 running == 1 且 IntOut0 == plan_id
        RC->>PLC: FC03 读 HR 202–219
    end
    RC->>PLC: FC10 复位 start = 0 (保持 allow_move = 1)
    RC-->>UI: 200 OK (outcome="started", steps, register_writes)
```

**异常回退与未知态锁定**：
- 在 `start_attempted=False` 且未发生写后通信异常时，触发 `StartRejected` 会把已写控制字全部清零，返回 `outcome="rejected"`（HTTP 409），不锁定服务。
- 一旦进入 `start_attempted=True`（已拉高 `allow_move` 并准备/已拉高 `start`），若等待运行反馈超时或拒绝，清零时**保留 `allow_move` 位**避免急停运动中的机械臂，并标记 `outcome="unknown"`（HTTP 502），写入 `controller.blocked_reason` 锁定后续启动与重配。流程模式下，现场核对后可用 [`POST /api/tasks/recover`](README.md#清空等待任务并恢复控制) 恢复控制。
- 每次 FC10 写入均记录 `elapsed_ms`、`address`、`words`、`acknowledged`，供界面逐条核对。

---

## 5. AGV（Flexiv AMR SDK / SEER）子系统架构

### 5.1 依赖与离线运行架构

- 采用官方 [flexivrobotics/flexiv_amr_sdk](https://github.com/flexivrobotics/flexiv_amr_sdk) v1.0.1 Python 绑定（`flexiv_amr.SeerAmrClient`，底层为 C++ `asio` + `pybind11`）。
- 为保持代码仓库轻量化并兼容所有平台，二进制 wheel 不随仓库提交；现场部署时从 [flexiv_amr_sdk Releases](https://github.com/flexivrobotics/flexiv_amr_sdk/releases) 下载对应平台/Python 版本的 wheel，在项目虚拟环境中执行 `uv pip install ./flexiv_amr-*.whl` 即可离线运行（启动时使用 `uv run --no-sync python -m mddriver`）。若未安装该 wheel，模块通过 `sdk_available()` 优雅降级并在前端明确提示，不影响机械臂 Modbus 功能。

### 5.2 五通道 SEER 协议集成（`mddriver/agv.py`）

`AgvController` 创建 `SeerAmrOptions`（`auto_connect=False, auto_reconnect=False`），显式管理与 SEER 控制器的 5 条 TCP 请求通道：

| 通道 | 默认端口 | 主要调用的 SDK 接口 / SEER API |
| --- | --- | --- |
| 状态通道 (`status_port`) | `19204` | `get_amr_info`(1000)、`get_amr_pose`(1004)、`get_amr_speed`(1005)、`get_block_status`(1006)、`get_battery_status`(1007)、`get_emergency_status`(1012)、`get_navigation_status`(1020)、`get_location_status`(1021)、`get_task_status`(1110) |
| 控制通道 (`control_port`) | `19205` | 建连通道管理（预留重定位/开环控制扩展） |
| 导航通道 (`navigation_port`) | `19206` | `execute_fixed_path_navigation`(3051)、`execute_specified_path_navigation`(3066)、`pause_navigation`(3001)、`resume_navigation`(3002)、`cancel_navigation`(3003) |
| 配置通道 (`config_port`) | `19207` | `clear_errors`(4009) |
| 操作通道 (`operation_port`) | `19210` | 建连通道管理（预留音频/DO 扩展） |

### 5.3 状态遥测与站点调用流程

1. **遥测采集与归一化**：
   - `get_amr_info()` 在建连时读取并缓存，后续轮询仅查询动态遥测（位置、电量、急停、避障、导航、任务进度、速度、定位状态），降低控制器负载。
   - 电量字段兼容 SEER 原生 `[0, 1]` 比例值与百分比值，统一计算 `battery_percent`；航向角同时输出弧度 `angle` 与角度 `angle_deg`；避障原因码（`0–10`）、导航任务状态码（`0–6`）与定位状态码（`0–3`）自动映射为中文语义文本。
   - 错误分级：`AmrRobotError`（控制器业务拒绝）保留 TCP 会话；连接/超时/IO 异常立即断开会话并强制显式重连。
2. **站点调用安全链路**：
   - 下发前实时读取急停状态、避障状态与当前位置：若 `emergency || driver_emc || soft_emc` 为真，直接抛出 `AgvRejected` 拒绝发送移动指令；若处于避障受阻，将受阻传感器信息附加至 `warnings`。
   - 起始站点解析顺序：`用户输入 source_id` → `当前站点 pose.current_station` → `"SELF_POSITION"`。
   - 单目标站点自动下发 **API 3051（固定路径导航）**；多目标直连站点按段串联 `(source -> t1, t1 -> t2, ...)` 自动下发 **API 3066（指定路径导航）**，每段生成唯一 `task_id`（`mddriver_nav_<timestamp_ns>_<idx>`）。
   - 指令被接受后若后续状态回读失败，仍如实返回 `outcome="dispatched"` 并附带告警，避免误判为未下发而导致操作员重复调用。

---

## 6. Web 服务、并发模型与 API 设计（`mddriver/web.py`）

### 6.1 双域隔离并发与缓存模型

机械臂域与 AGV 域拥有**完全独立**的锁集合、连接版本对象与采样缓存，两者的轮询、连接与控制互不阻塞：

- **三元同步原语**（机械臂：`operation` / `command_pending` / `poll_in_progress`；AGV：`agv_operation` / `agv_command_pending` / `agv_poll_in_progress`）：
  - 交互写操作（`POST`）先获取 `command_pending`，若后台轮询正在进行（`poll_in_progress` 置位），最多等待当前一次采样完成即可接管 `operation` 锁，避免被多标签页轮询饿死。
  - 后台轮询（`GET ?poll=1`）在 `command_pending` 被占用或拿不到 `operation` 锁时直接返回 `{"ok": true, "skipped": true}`，绝不排队积压。
- **1 秒共享采样缓存（`FeedbackSample`）**：
  - 多浏览器标签页同时监控同一连接时，1 秒内共享最近一次采样结果与 `sampled_at`；通信失败后在 1 秒窗口内复用缓存错误实现自动退避。
  - 手动刷新（不带 `poll=1`）绕过缓存立即触发实时读取。
- **单调递增 `connection_id` 防陈旧机制**：
  - 每次连接切换、断开或参数热更新均递增 `connection_id`。所有 `POST` 与自动轮询请求均携带当前页持有的 `connection_id`，若不匹配立即返回 `409 Conflict`，防止多标签页场景下把指令发给已切换的设备或旧配置。

### 6.2 HTTP API 清单

流程模式的设备接口、任务队列和联锁使用示例见 [README 的流程 API](README.md#流程-api)。此模式下，`/api/start` 和 `/api/write` 返回 403。

| 分组 | 方法与路径 | 说明 |
| --- | --- | --- |
| **静态资源** | `GET /`, `/styles.css`, `/app.js` | 返回控制台页面与静态资产（`Cache-Control: no-store`） |
| **机械臂 · 配置** | `GET /api/config` | 返回机械臂连接状态、运行参数、`connection_id`、`start_allowed` 与 `blocked_reason` |
| **机械臂 · 状态** | `GET /api/status` / `GET /api/status?poll=1&include_plan_id=1&connection_id=<id>` | 手动即时采样 / 1 秒共享自动轮询 |
| **机械臂 · TCP 连接** | `POST /api/connection` | 建立或切换 Modbus TCP 会话（支持仅传 `host`/`port`，其余参数沿用当前或默认值） |
| **机械臂 · 热更新参数** | `POST /api/settings` | 保持现有 TCP 连接不断开，热更新 `plan_id`/`route_index`/`unit_id`/`inputs`/`outputs`/`exclusive_control_word`（拒绝修改 IP/Port） |
| **机械臂 · 断开** | `POST /api/disconnect` | 主动关闭 TCP 会话并保留当前运行参数 |
| **机械臂 · 启动** | `POST /api/start` | 校验 `confirmed=true` 与多条路由值列表 `routes`（支持按逻辑通道编号 `index`：`int` `0–15` / `bool` `0–255` / `float` `0–31`，同时兼容原始 `address` 与旧版单 `route_value`），执行 6 步启动握手 |
| **机械臂 · 手动写入** | `POST /api/write` | 保持 TCP 会话，按通道编号 `index`（或原始 `address`）向 `int`/`float`（FC10 写 2 字）或 `bool`（FC05 写单线圈）写入任意值，不触发启动握手（只读模式与未知态锁定下禁止） |
| **AGV · 配置** | `GET /api/agv/config` | 返回 AGV SDK 可用性、连接状态、端口、超时与常用站点 |
| **AGV · 状态** | `GET /api/agv/status` / `GET /api/agv/status?poll=1&connection_id=<id>` | 手动即时采样 / 1 秒共享自动轮询（位置、电量、急停、避障、导航等） |
| **AGV · TCP 连接** | `POST /api/agv/connection` | 建立或切换 SEER 5 通道 TCP 连接并读取首帧遥测 |
| **AGV · 热更新参数** | `POST /api/agv/settings` | 保持现有 TCP 连接不断开，热更新常用测试站点列表（拒绝修改 IP/端口） |
| **AGV · 断开** | `POST /api/agv/disconnect` | 关闭 AGV 5 通道会话并保留常用站点 |
| **AGV · 站点导航** | `POST /api/agv/navigate` | 校验 `confirmed=true` 与急停互锁，派发 API 3051（单点）或 API 3066（多段路径） |
| **AGV · 导航控制** | `POST /api/agv/control` | 执行 `pause` / `resume` / `cancel` / `clear_errors` |

### 6.3 安全防护边界

- **监听地址**。服务默认监听回环地址。流程 API 可监听指定 IPv4 并限制来源网段（`--lan-network`，对所有路径生效），也可使用 `0.0.0.0` 接受所有 IPv4 接口上的连接。
- **Host 与 Origin 校验**。页面与 `/api/*` 要求单一 `Host` 与请求到达的本机 IPv4 地址和端口匹配，通过 `127.0.0.1` 连接时也接受 `localhost`。流程 API 可用 `MDDRIVER_LOOPBACK_PORT` 指定一个 SSH 转发端口，仅在两端均为 `127.0.0.1` 时接受该回环地址及端口。`POST` 要求同源 `Origin`，流程 API 也接受程序客户端省略 `Origin`。请求使用 JSON，正文上限为 `8192` 字节。模型接口 `/api/v1/*` 面向程序与跨域模型客户端，仅受网段限制，并且是唯一返回 CORS 头（`Access-Control-Allow-Origin: *`）的路径；设备控制接口永远不返回 CORS 头。
- **响应安全头**：所有响应统一注入 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff` 与 `Content-Security-Policy: default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'`。

---

## 7. 前端工作台架构（`mddriver/static/`）

- **双页签独立状态机**：通过 `activeTab`（`'robot' | 'agv'`）切换视图，自动暂停非活动页签的 `setTimeout` 轮询定时器；监听 `visibilitychange` 在页面不可见时停止一切轮询。
- **TCP 连接与运行参数解耦交互**：
  - 机械臂与 AGV 在已连接态下自动锁定 IP/Port 输入框；修改方案 ID、路由编号、站号、I/O 位号、控制权限或 AGV 常用站点时，通过 `change` 事件或显式「应用参数 / 保存站点」按钮调用热更新接口，**不清空历史遥测、不中断自动轮询、不重建 TCP**。
- **失效与断线视觉语义**：刷新失败或连接断开时，将状态标签切为 `stale`（灰显保留“上次成功读数”及采样时间戳）并自动取消现场确认勾选，防止操作员依据陈旧画面误下发启动或移动指令。
- **零 XSS 渲染**：所有动态文本统一通过 `textContent` 与 `document.createElement` 构建，不使用 `innerHTML`。
- **SSE 实时推送（`/tasks`）**：`tasks.js` 通过单条 `EventSource('/api/v1/events')` 接收 `snapshot`、`queue`、`task_report`、`preview`、`robot`、`agv` 事件，只占浏览器 1 个连接槽；连接建立后停止 1.5 秒轮询，断线时自动回退到原有轮询，页面隐藏时关闭事件流。

### 7.1 事件流与异步长等待

- `EventBus`（`mddriver/events.py`）把工作线程里的状态变化（队列、视觉任务阶段、预览开关、任务结果）线程安全地投递给 asyncio 订阅者；慢消费者队列满时丢弃最旧事件，绝不阻塞硬件线程。
- `GET /api/v1/events`：多路复用事件流，先推 `snapshot`，随后推变化；有订阅者期间才在后台刷新 AGV 状态。`GET /api/v1/vision-tasks/{task_id}/events`：单个视觉任务的阶段事件，任务结束后自动关闭。两者每 15 秒发送 `: keepalive`，服务停止时立即结束。
- `GET /api/v1/vision-tasks/{task_id}?wait_state=...&timeout=...` 已改为异步等待，不再占用工作线程。设备类路由保持同步函数（线程池执行），客户端断开不会中断机械臂/AGV 握手。

---

### 可选的任务回调与电批服务

`MDDriverRuntime` 管理两项服务的生命周期，配置及 HTTP 示例见 [下游接入指南](DOWNSTREAM.md)。设备动作仍由现有队列和控制类执行。回调发送和 E350 采集不复用机械臂或 AGV 的网络连接。

- 任务登记时在 SQLite 同一事务内写入请求编号、目标地址和首个事件。任务线程和视觉协调器在状态改变时记录事件，按任务分配递增序号。投递线程在数据库锁外执行网络 I/O。回调与队列入库失败时拒绝新登记，执行期间记录失败则告警并保留现有设备握手。已有 SSE EventBus 继续使用有界内存队列。任务页通过可选 `?heartbeat=1` 检测长时间静默并恢复查询。
- 每个回调目标独立调度，重试时沿用同一 ID 和事件正文。确认收照、接受判定、新抓拍或任务结束时，过时的待决通知失效。接收端核对任务状态和抓拍号，以处理已在网络中的旧消息。进程重启后，尚未结束的回调任务登记为 unknown，禁止根据通知重放设备动作。
- 工作台 `/tasks#e350` 通过 `/e350/api` 管理外部 Modbus TCP 连接。未配置或已断开时不访问设备。仅在读取计数与结果成功后保存连接设置，切换目标时撤销原设备的控制授权。TCP/RTU 转换和网关进程由外部系统负责。后台采集与手动控制互斥。
- `e350/handshake.py` 在明确启用期间运行独立线程，复用现有机械臂会话和操作锁。BitOut32 必须先归零再上升。BitIn32 表示忙，确认停机后依次发布 BitIn34 结果、清忙、置 BitIn33 完成。请求未撤销时不重复启动。自动路径核对程序和连接状态，使用单调时钟超时，不依赖网页心跳。与手动路径共用驱动器参数写入、启停核对和历史去重。
- 可选取钉认帽使用 BitOut33，反馈 BitIn35–37。请求保持时自由转，下降沿触发停转。认帽与拧紧互斥，检测转速并核对停机后独立发布认帽结果。结果至少保留 1 秒，不计入拧紧记录。手动和自动共用站点限值与整组读回，机器人无需选择任务号。
- `e350/parameters.py` 定义任务 0–15 的配方和驱动器全局参数，前端按同一字段表显示单位、精度和限值。按组编辑时核对旧值，单字用 FC06，双字用 FC16，写后读回。手动写入要求调度暂停、任务空闲、已连接设备通过状态检查及当前操作的心跳。电批调试占用或停止未确认时拒绝恢复调度和直接启动。心跳与停止请求仍可进入。
- 拧紧结果与累计计数在同一个事务写入，管理员按已查询的范围和快照上限清理记录。删除和审计同事务，保留计数游标和 ID 上限。日志与回调使用独立数据库，不随 SSE 订阅结束而停止采集。

## 8. 测试与验证架构（`tests/`）

项目无需真实硬件即可在本地通过双协议回环模拟器完成全链路自动化测试：

- **`tests/test_webhooks.py`** 及 **`tests/test_fastapi_sse.py`** 覆盖短连接、丢失应答、签名、重试、过期、重启和视觉事件并行接收。
- **`tests/test_e350_*.py`** 覆盖本机 TCP 模拟从站、连接试读、配置持久化、换站撤权、计数变化、历史导出和管理员限制，以及手动动作互锁、丢失回显和停止未确认。
- **`tests/fake_amr_sdk.py`**：`flexiv_amr` 的测试替身（通过 `patch.object(mddriver.agv, "_flexiv_amr", fake_amr_sdk)` 注入），使 AGV 与视觉流程测试可在没有 Linux 二进制 wheel 的机器上运行。
- **`tests/test_fastapi_sse.py`**：路由覆盖（OpenAPI）、CORS 与同源隔离、JSON 守卫、SSE 快照与实时事件、视觉任务事件流、异步 `wait_state`、`retry_power` 的 `param` 覆盖、`CaptureStore` 字节上限、相机洁净 JPEG 复用与嵌套预录。

- **`tests/modbus_peer.py`（`FlexivSimulator`）**：基于 `pymodbus` `ModbusTcpServer` 实现的 v2.0.0 零基地址从站模拟器，完整模拟上升沿清错、电机使能、程序请求、方案 ID 确认回读、允许运动互锁与运行时长状态机。
- **`tests/seer_peer.py`（`SeerSimulator`）**：基于原生 TCP Socket 实现的 5 通道 SEER 二进制帧模拟器（`0x5A 0x01` 帧头 + JSON 载荷），直接驱动真实的 `flexiv_amr.SeerAmrClient` C++ 绑定进行端到端集成测试。
- **测试覆盖维度**：
  - `test_modbus_transport.py`：报文十六进制校验（`00 ca 00 12`、FC10 低字在前）、3 秒建连等待、超时关流不重连、匹配异常码保留会话。
  - `test_startup.py`：6 步写序校验、急停/远程/暂停/未独占互锁拒绝、方案回读不一致阻断、启动应答丢失后永久锁定。
  - `test_connection.py`：HTTP 同源与参数校验、1 秒共享轮询与退避、并发断连等待、陈旧 `connection_id` 拒绝、`/api/settings` 热更新复用单条 TCP。
  - `test_agv.py`：TOML 配置校验、真实 SDK 遥测（位置/电量/急停/避障/导航）、API 3051/3066 站点调用、急停互锁、暂停/恢复/取消/清错控制、`/api/agv/settings` 热更新不重连 TCP。
  - `test_bitin_probe.py`：逐地址线圈脉冲序列化、运行/暂停前检阻断、中断复位与断流止损。

---

## 9. 部署与运行模式

| 启动命令 | 适用场景 | 行为特征 |
| --- | --- | --- |
| `uv run --locked python -m mddriver` | 现场联调与测试（默认） | 机械臂与 AGV 均可在 Web 页面自由配置 TCP 与运行参数；机械臂默认只读，勾选独占控制字后开放启动 |
| `uv run --locked python -m mddriver --robot-config robot.local.toml` | 产线只读监控 | 锁定机械臂配置（隐藏配置卡，禁用 `/api/connection` 与 `/api/settings`），禁止机械臂启动 |
| `uv run --locked python -m mddriver --robot-config robot.local.toml --enable-start` | 产线受控启动 | 锁定机械臂配置并开放启动（仍要求配置内 `exclusive_control_word = true`） |
| `uv run --locked python -m mddriver --agv-config agv.local.toml` | 固定 AGV 车辆控制台 | 锁定 AGV 连接参数，首次打开若机械臂未配置则自动切换到 AGV 页签，点击刷新即可建连 |
