# MDDriver · Flexiv 机械臂、AGV 与 E350 电批

详细系统设计、协议映射、并发与安全架构见 [技术架构说明文档](ARCHITECTURE.md)。

## 下游系统与 E350 接入

[下游接入指南](DOWNSTREAM.md) 提供任务回调、断线补查、签名验证、视觉判定、E350 设置、控制与拧紧历史清理的完整流程。

- 在流程 API 启动参数后加 `--webhook-config webhook.local.toml`，配置参考 [回调示例](webhook.example.toml)。下游可通过短连接接收任务与视觉事件，SSE 与轮询仍可独立使用。
- 在工作台 [E350 电批](http://127.0.0.1:8082/tasks#e350) 管理外部 Modbus TCP 连接、实时 I/O 和拧紧历史。真机控制默认关闭。在本机或配置的局域网内核对限值并授权后，I/O 控制下可选择任务 0–15 编辑配方。通信控制下直接设定扭矩、角度和速度，可手动下发或启用机器人握手（BitOut32 请求、BitIn32–34 反馈）。真机授权和参数齐备时，机器人接入后默认自动握手。进入手动调试会暂停握手，退出时核对停机和请求归零。TCP/RTU 转换由外部设备或独立服务承担。启动配置和管理员清理见 [E350 示例](e350.example.toml) 及[接入指南](DOWNSTREAM.md#4-e350-电批)。
- 仅需原功能时无需配置这两个文件。新功能使用 Python 标准库和已有 FastAPI 依赖。

## 流程 API

> 相机与视觉检测（`/api/v1/*`）的下游调用说明见下文「下游调用指南：相机与视觉检测 API」。全部接口（`/api/*` 与 `/api/v1/*`）由同一个 FastAPI 服务提供，`/docs`（OpenAPI）列出所有接口；本节的机械臂 / AGV / 队列接口的字段与流程以本文为准。

Mac 本机访问 `http://127.0.0.1:8082`。局域网设备使用 Mac 当前的 IPv4 地址和 `8082` 端口。服务监听 `0.0.0.0`，切换网络后更新客户端使用的地址即可。流程 API 使用 HTTP，请部署在受控网段。E350 管理员操作另需验证。

### 访问服务与查询状态

需要手动启动服务时，在项目目录执行以下命令。`--managed-api` 会启用流程控制。

```bash
uv run --no-sync python -m mddriver --managed-api \
  --listen 0.0.0.0 --port 8082 \
  --robot-config robot.local.toml --agv-config agv.local.toml
```

```bash
MD_API=http://127.0.0.1:8082
md_post() {
  curl -sS -H 'Content-Type: application/json' --data-binary "$2" "$MD_API$1"
}

curl -fsS "$MD_API/api/health"
curl -fsS "$MD_API/api/config"
curl -fsS "$MD_API/api/agv/config"
```

`GET /api/health` 的 `ok: true` 和 `mode: "managed"` 表示服务在线。通过设备配置里的 `session_connected` 检查各自连接。`POST` 使用 `application/json` 对象，正文最多 8192 字节。程序客户端可省略 `Origin`，浏览器带上的 `Origin` 须与 API 同源。

| 查询 | 返回 |
| --- | --- |
| `GET /api/programs` | `programs` 包含程序、站点及测试盘条件。程序 2 返回 `int2_options` 和 `int2_default`。流程模式还返回 `home`，含任务类型、名称和固定站点。 |
| `GET /api/plates` | `plates`，含 `int2`、名称及能力，源表中的空白名称和按钮栏返回 `null` |
| `GET /api/status` | 机械臂实时 `status`，含 `plan_id`、`running`、`request`、`motor` 等反馈 |
| `GET /api/agv/status` | AGV 实时 `status`，含站点、定位、车速及导航状态 |

状态响应的 `sampled_at` 是 Unix 时间戳（秒）。客户端若要共享一秒内的采样，可用 `/api/status?poll=1&include_plan_id=1&connection_id=<机械臂版本>` 或 `/api/agv/status?poll=1&connection_id=<AGV版本>`。`skipped: true` 表示本轮没有新采样，读取失败时当前状态应视为未知。机械臂已连接时，服务在后台约每秒用 FC03 批量读取 HR 202–219 以保活，浏览器关闭后保活继续。会话中断后，通过连接接口或任务页重新连接。

### 提交与管理任务队列

1. 读取两个设备的配置和状态。执行任务需要两台设备已连接，且机械臂反馈允许启动。需要先核对待执行任务时，用 `md_post /api/tasks/pause '{}'` 暂停调度。
2. 确认现场允许执行后，通过 `POST /api/tasks` 提交一条程序或回 Home 任务。下面两条命令分别登记从 LM4 取 2 号盘、返回 Home 的任务。每条请求需要 `confirmed: true`。
3. 保存 HTTP `202 Accepted` 响应中的 `status_url`，用 `GET` 轮询这条任务。在暂停状态下，核对 `pending` 的顺序后执行 `md_post /api/tasks/resume '{}'` 开始调度。

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":3,"int2":2}'
md_post /api/tasks '{"kind":"home","confirmed":true}'
curl -fsS "$MD_API/api/tasks"
```

`kind: "home"` 由服务固定派往 LM6。服务先确认机械臂 IDLE，再调度 AGV，并在确认到站且停稳后完成任务。若 AGV 已在 LM6 且设备状态正常，任务直接完成。

调用方也可通过 `kind: "navigate"` 提交自定义导航。`target_ids` 为按行驶顺序排列的 1–16 个站点 ID。可选字段有 `source_id`（指定时须与当前站点一致）、`max_speed`（0.05–3.0 m/s）、`angle`（±2π rad）和 `method`（`forward` 或 `backward`）。需要安全重试入队请求时，首次提交就带上唯一的 `request_id`（1–128 字符）。同一个 `request_id` 搭配相同任务参数重试会返回已有的 `task.id`，有效范围为本次服务中仍可查询的任务。参数不同则返回 409。

各类队列任务均可选填 `callback_url`，同一 `request_id` 重试时保持地址不变。启用回调的 202 回执含 `delivery_url`，通过 `GET /api/tasks/{task_id}/deliveries` 查看每条通知的状态与重试次数。带回调的请求编号在数据库内保留，任务已移出内存时重复提交返回 409。

| 方法和路径 | 请求与结果 |
| --- | --- |
| `POST /api/tasks` | 登记单条任务，返回 `202`、`task` 和相对地址 `status_url`。任务含 `id`、`kind`、`parameters`、`state` 和 `message`。 |
| `POST /api/tasks/program-15` | 以 `{"confirmed":true,"request_id":"program-15-001"}` 登记程序 15，按队列顺序在当前工位执行。返回与 `POST /api/tasks` 相同的 `202` 回执。 |
| `GET /api/tasks` | 返回执行中任务 `active`（无任务时为 `null`）、等待列表 `pending`、最近结束记录 `history`，以及 `paused` 和 `pause_reason`。 |
| `GET /api/tasks/{task_id}` | 查询单条任务，返回 `task`、队列的 `paused` 和 `pause_reason`。任务 ID 不存在或已超出保留范围时返回 `404`。 |
| `POST /api/tasks/reorder` | `{"expected_order":["id-A","id-B"],"task_ids":["id-B","id-A"]}`。分别传入读取时和调整后的完整等待顺序，使用 `pending` 中的实际 ID。等待队列已变化时，返回 409，重新读取后再调整。 |
| `POST /api/tasks/cancel` | `{"task_id":"id-A"}`。取消指定的等待任务，记录为 `cancelled`。 |
| `POST /api/tasks/pause`、`POST /api/tasks/resume` | 传 `{}` 暂停或恢复调度。暂停期间，已在 `active` 的任务可以继续执行至结束。 |
| `POST /api/tasks/recover` | 现场核对后，取消所有等待任务，清除软件控制锁和暂停原因。请求与条件见下文。 |

队列操作成功后返回更新后的队列视图。机械臂与 AGV 一次共用一个执行名额，最多有 100 条未结束任务，最近结束记录最多保留 30 条。服务重启时内存队列和任务历史清空，已开启的回调投递记录和拧紧历史保留在各自的 SQLite 数据库中。

轮询单条任务时，将下发回执里的 `status_url` 拼到服务地址后。`task.state` 为 `queued` 时表示等待，`running` 包括联锁检查、IDLE、导航及实际动作，`task.message` 显示当前步骤。收到 `completed`、`failed`、`unknown` 或 `cancelled` 时可结束轮询。`failed` 或 `unknown` 会暂停调度并保留后续任务。启动前发现设备未连接或配置变更等情况时，任务可留在 `pending` 并暂停调度。先查看 `message`、`pause_reason` 和现场反馈，再决定调整队列或恢复调度。

```bash
curl -fsS "$MD_API/api/tasks/<task_id>"
```

### 水盘任务 API 调用示例

先按「访问服务与查询状态」设置 `MD_API` 和 `md_post`，确认机械臂和 AGV 已连接、现场允许执行。以下示例通过 `POST /api/tasks` 提交 12 号水盘的任务。使用其他水盘时，将五条请求的 `int2` 统一改为对应盘号（12–18）。`program_id` 对应 `IntIn0`，`int2` 对应 `IntIn2`。MDDriver 根据程序选择 AGV 站点。

**每次只提交一步。** HTTP `202 Accepted` 表示已入队。用 `GET` 轮询响应中的相对路径 `status_url`，确认 `task.state` 为 `completed` 且满足下一步工艺条件后再继续。若任务失败或队列暂停，先检查 `task.message` 和 `pause_reason`。

**1. 从盘架取水盘（LM4）**

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":3,"int2":12}'
```

**2. 放置水盘到 Stage（LM1）**

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":13,"int2":12}'
```

**3. 从 Stage 取出水盘，绕 Rz 旋转 180° 后放回 Stage（LM1）**

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":7,"int2":12}'
```

**4. 从 Stage 取水盘（LM1）**

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":14,"int2":12}'
```

**5. 将水盘放回盘架（LM4）**

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":10,"int2":12}'
```

### 清空等待任务并恢复控制

出现「控制结果未确认」或 AGV 到站超时时，先在现场核对机械臂控制输入、盘的位置和两台设备是否停稳，再在 `/tasks` 的「任务队列」点击「清空任务并恢复」。恢复时读取实时反馈，要求机械臂处于远程模式、无故障、无急停且无程序运行或暂停。AGV 须结束导航、停稳、定位有效且无急停。若现场确有设备故障，先在设备端处理。

API 客户端使用 `POST /api/tasks/recover`。`connection_id` 和 `agv_connection_id` 取两个设备配置的当前版本。`expected_order` 使用 `GET /api/tasks` 返回的完整等待 ID 顺序，队列空时传 `[]`。

```json
{"confirmed":true,"connection_id":101,"agv_connection_id":102,"expected_order":["id-A","id-B"]}
```

成功后返回 `200` 和更新后的队列。等待任务记录为 `cancelled`，可在「最近任务」查看。恢复操作只读设备反馈，清理服务内的控制锁和任务状态。需要继续工作时重新下发任务。设备正在执行、反馈未满足条件、连接版本或等待队列已变化时保持锁定。`/api/tasks/resume` 仅恢复队列调度。

### 程序、站点与完成判据

| 程序 ID | 操作 | 站点 |
| --- | --- | --- |
| 1 | IDLE | 无指定站点 |
| 2 | 酶标仪电源（开机或关机） | LM1 |
| 3 | 从标准盘架取盘 | LM4 |
| 4 | 将盘放入中转位 | LM1 |
| 5 | 从中转位取盘并放入酶标仪 stage | LM1 |
| 6 | 从 stage 取盘，翻转 180° 至 bottom 后放回 | LM1 |
| 7 | 从 stage 取盘，绕 Rz 旋转 180° 后放回 | LM1 |
| 8 | 将标准盘从 stage 取出并放入中转位 | LM1 |
| 9 | 从中转位取盘 | LM1 |
| 10 | 将盘放回标准盘架 | LM4 |
| 11 | 从 stage 取盘，按下盘上按钮后放回 | LM1 |
| 12 | 视觉拍照检测（`int3`：1 开关机拍照，2 stage 放入检测拍照） | LM1 |
| 13 | 放置水盘到 stage | LM1 |
| 14 | 从 stage 取水盘 | LM1 |
| 15 | 当前工位直接执行，不写盘号或拍照类型 | 当前工位，不自动导航 |
| 16 | 安装两根导轨 | 当前工位，不自动导航 |
| 17 | 背板锁附 | 当前工位，不自动导航 |

`program_id` 通过 `IntIn0` 写入工程 ID，`int2` 写入 `IntIn2`。程序 1 可省略 `int2`。程序 2 的 `int2` 为 `0`（关机）或 `1`（开机），省略时按 `1` 写入。程序 3–11、13、14 必须传入盘号。任务页和 API 使用相同的盘号限制。

程序 16（安装两根导轨）和 17（背板锁附）与 15 共用当前工位执行逻辑。通过 `POST /api/tasks` 提交，沿用队列、授权及设备联锁。三者均不自动导航，不接受 int2、int3。程序 15 专用接口不接受其他程序号。程序目录不证明现场已安装相应机械臂程序，使用前须独立核验工艺、工位和程序映射。

程序 15 在执行时所在的工位启动，调用方须确认该工位适合现场程序。可用专用接口或原有 `POST /api/tasks` 提交，也可在队列空闲时用 `POST /api/programs/start` 直接启动。程序 15 不接受 `int2` 和 `int3`，保留 AGV 停稳、机械臂启动、电批空闲等联锁及 `BitIn12` 标定逻辑。详见[程序 15 调用说明](DOWNSTREAM.md#程序-15)。

| 程序 ID | 操作 | 允许的 `int2` |
|---|---|---|
| 3、7、10 | 盘架取盘、Rz 旋转、放回盘架 | 1–18 |
| 4、5、8、9 | 经过中转位取放盘 | 1–11（仅标准盘） |
| 6 | 长边翻转 | 1–3 |
| 11 | 按盘上按钮 | 1–2 |
| 13、14 | 水盘放入 Stage、从 Stage 取出 | 12–18（仅水盘） |

程序 12 不使用盘号，用 `int3`（`IntIn3`，HR 26–27）选择拍照类型，默认 1。程序 11、12 需要相机握手，请通过 `/api/v1/vision-tasks` 提交（见「下游调用指南」）。`POST /api/tasks` 与 `POST /api/programs/start` 可附带可选的 `force_calibration: true`，强制本次启动写 `BitIn12=true`（AGV 移动后的首次启动总会自动标定）。用 `/api/plates` 获取可用能力。[测试盘统计 PDF](<测试盘统计-PDF.pdf>)

确认现场允许关机后，可通过以下请求登记关机任务。在手动任务页选择程序 2 后，也可从「电源操作」选择开机或关机。

```bash
md_post /api/tasks '{"kind":"program","confirmed":true,"program_id":2,"int2":0}'
```

1. **启动前检查**。AGV 导航未结束或未停稳时，服务阻止机械臂动作。上一个机械臂程序尚未完成时，服务阻止下一条设备动作。
2. **移动前完成 IDLE**。程序需要换站或请求 AGV 导航时，服务自动执行 IDLE，已有同一设备连接下的有效 IDLE 则复用。服务先确认程序 1 的运行反馈，再等待 `running=false`（默认 `BitOut3=0`），并检查远程模式、急停、暂停和故障。等待 IDLE 最多 120 秒。
3. **到站后启动程序**。服务等待 AGV 导航完成、目标站点相符、定位有效且停稳，等待上限为 300 秒。程序启动前会再校验一次站点和车辆状态。服务启动、执行「清空任务并恢复」，或发现 AGV 移动后，都会记录为未标定，下一次启动机械臂程序时自动写入 `BitIn12=true`。确认该程序结束且 AGV 保持原位后，后续程序使用 `false`。调用方只需传 `program_id` 和适用的 `int2`。
4. **等待队列任务完成**。服务确认本次程序已启动后，最多再等待 300 秒。`running=false` 且安全检查通过即确认完成，停机时工程 ID 可以归零。下一次程序启动时仍按启动握手校验工程 ID、程序请求和电机状态。导航任务在到站确认后完成。若单站点导航的目标已是当前站点，队列会检查设备状态并可直接记录完成。

`BitOut3` 是程序运动反馈。IDLE 全程没有运动时，`BitOut3` 持续为 `0`，此类 IDLE 需要控制器提供本次执行确认或可靠的安全到位反馈，才能据此放行 AGV。

### 设备连接、设置与直接下发

使用 `/api/config` 或 `/api/agv/config` 返回的整数 `connection_id` 作为对应设备的版本号。连接、设置和断开成功后，使用响应中的 `config.connection_id` 发下一次请求。版本不匹配时返回 409，重新读取对应配置。连接参数默认仅在本次运行期间生效。

在 `/tasks` 的机械臂或 AGV 卡片中展开「IP 和端口设置」。

1. 已连接时先点「断开连接」，编辑 IPv4 和端口。若只想重建同一地址的 TCP 会话，直接点「重新连接」。
2. 点「连接」，确认卡片显示已连接且反馈正常。连接失败时按卡片提示修正参数。
3. 点「保存配置」，将当前已验证的地址和端口写入服务启动时指定的 TOML。重启后保留地址，仍需手动连接。未指定启动文件时不能保存。

现场机械臂 `192.168.0.144:502`（站号 1）默认由 MDDriver 独占 HR4，同一地址重连时沿用当前设置。启动文件中显式指定的 `exclusive_control_word = false` 仍然有效。独占表示允许 MDDriver 整字写入并清零未绑定位，不能阻止其他客户端同时写入。共享该字的设备须关闭此项。

在工作台更换机械臂 IP 或端口后，控制字独占会关闭，保存时也不会继承旧设备的独占授权。请重新核对 I/O 和控制字独占设置。任务执行、机械臂程序暂停或 AGV 移动、导航期间，页面和服务端均会锁定连接变更。

下面的 `101`、`102` 是示例版本。执行前替换为实际版本，并核对地址及参数。

| 请求 | JSON 请求体或字段 |
| --- | --- |
| `POST /api/connection` | `{"connection_id":101,"host":"192.168.0.144","port":502}`，可选 `unit_id`。建立连接或切换地址。 |
| `POST /api/agv/connection` | `{"connection_id":102,"host":"192.168.0.145"}`，可选 `status_port`、`control_port`、`navigation_port`、`config_port`、`operation_port`。 |
| `POST /api/connection/save`、`POST /api/agv/connection/save` | 仅传当前设备的 `{"connection_id":101}`，保存前需已连接且配置返回 `can_save_endpoint: true`。重建连接时向相应的 `/connection` 请求增加 `"reconnect":true`。 |
| `POST /api/settings` | `{"connection_id":101,"exclusive_control_word":true}`。首次部署或更换机械臂地址后，先核对 I/O 绑定与控制字独占，再按需启用。 |
| `POST /api/agv/settings` | `{"connection_id":102,"stations":["LM1","LM4","LM6"]}`。提交完整常用站点列表。 |
| `POST /api/disconnect`、`POST /api/agv/disconnect` | `{"connection_id":101}` 或 `{"connection_id":102}`，使用对应设备版本。 |

既有客户端可在队列空闲时直接下发。`POST /api/programs/start` 使用 `{"connection_id":101,"program_id":3,"int2":2,"confirmed":true}`，经过联锁后返回 `outcome: "started"`。`POST /api/agv/navigate` 使用 `{"connection_id":102,"target_ids":["LM6"],"confirmed":true}`，车辆接收导航后返回 `outcome: "dispatched"`。若单站点导航的目标已是当前站点，直接调用返回 400。收到启动或派发响应后，继续查询设备反馈确认动作完成。跨站启动可能等待 IDLE 和到站，客户端需为这些步骤留足超时。

`GET /api/tasks/current` 返回当前或最近一次直接下发的 `task`，包括 `path`、`message`、`http_status` 和 `outcome`。请求处理中 `http_status` 为 `null`。客户端断开后仍可查询。需要按 ID 查询到动作结束时，使用 `POST /api/tasks` 提交并轮询返回的 `status_url`。

`POST /api/agv/control` 使用 `{"connection_id":102,"action":"pause"}` 向 AGV 发送导航控制。`action` 可为 `pause`、`resume`、`cancel` 或 `clear_errors`。队列调度的暂停与恢复使用 `/api/tasks/pause` 和 `/api/tasks/resume`。

### 暂停、继续、停止、清错与机械臂速度

使用 `POST /api/robot/control`。从 `GET /api/config` 取当前机械臂 `connection_id`，并传入 `confirmed: true`。以下命令将速度倍率设为 35%，请替换示例中的连接版本。

手动工作台的「机械臂」卡片也提供暂停、继续、停止、清错和速度设置。操作结果显示在卡片下方，完整请求及响应可在「请求结果」展开查看。

```bash
md_post /api/robot/control '{"connection_id":101,"confirmed":true,"action":"set_speed","speed":35}'
```

| `action` | 现场输入 | 成功判据 |
| --- | --- | --- |
| `pause` | `BitIn5` 上升沿 | `paused=true`。活动任务继续占用队列，查询显示已暂停。 |
| `resume` | 启动信号（现场 `BitIn0`）上升沿 | 原程序处于暂停状态且 AGV 停稳、定位有效、仍在原工位，才允许继续。确认 `running=true` 且 `paused=false` 后返回成功，沿用原任务 ID。 |
| `stop` | `BitIn1` 上升沿 | `running=false` 且 `paused=false`。活动任务标记 `cancelled`，队列暂停，核对现场后可恢复调度。 |
| `clear_errors` | `BitIn6` 上升沿 | 已停止且 `fault=false`。队列和软件控制锁按各自的恢复接口处理。 |
| `set_speed` | `IntIn1`（HR 22–23） | `speed` 为整数百分比 1–100。`outcome: "acknowledged"` 表示控制器已应答写入。 |

脉冲操作返回 `outcome: "confirmed"` 和机械臂反馈。`resume` 继续已暂停的机械臂程序，恢复队列调度使用 `POST /api/tasks/resume`。运行中可暂停、停止或设置速度，启动握手占用 Modbus 会话时返回 409。控制结果未知时返回 502，需要核对设备反馈。软件停止使用控制器的「停止程序」指令。

位号按 Elements「远程模式 → Modbus TCP」绑定填写到 `robot.local.toml` 的 `[inputs]`，对应键为 `pause`、`stop` 和 `clear_error`。速度范围与上升沿定义见 [Flexiv Elements 用户手册 §9.1.2、§9.1.4.4](<Flexiv Elements 用户手册_V3.9_zh-CN.pdf>)。

常见错误包括参数无效（400）、访问来源校验失败（403）、连接版本变化或设备联锁冲突（409）、请求类型错误（415）、设备通信或反馈异常（502）及直接调用等待超时（504）。队列有等待或执行中的任务时，直接下发返回 409。若响应包含 `outcome: "unknown"`，先核对实际动作和设备状态再继续。

### 网页下发示例

1. 打开 `http://127.0.0.1:8082/tasks`，或从其他设备访问 `http://<Mac 当前 IPv4>:8082/tasks`，按页面提示连接已配置的机械臂和 AGV。
2. 选择程序或「回 Home」。程序需要盘号或电源操作时，填入对应选项。确认现场条件后加入队列，由服务确定目标站点。
3. 在「任务队列」查看当前步骤和最近结果，可上移、下移或取消等待任务，也可暂停或恢复调度。展开「查看 API 请求和响应」可核对提交和队列操作的返回。

## 打开工作台

1. 在项目目录执行 `uv run --locked python -m mddriver`（或已安装 AGV SDK 后执行 `uv run --no-sync python -m mddriver`），打开 http://127.0.0.1:8080。项目需要 Python 3.11 或更新版本；如需启用 AGV 站点控制功能，请使用 Python 3.10/3.12 从 [flexiv_amr_sdk Releases](https://github.com/flexivrobotics/flexiv_amr_sdk/releases) 下载对应平台的 `flexiv_amr` wheel 并执行 `uv pip install ./flexiv_amr-*.whl`。
2. 页面顶部可在「机械臂启动（Modbus TCP）」与「AGV 站点控制（Flexiv AMR）」两个面板间切换。
3. **机械臂启动**：
   - 在「连接机器人（TCP）」仅填写机器人 IPv4 与端口，点击「连接机器人」建立并维护 TCP 会话（建连后等待 3 秒，首次用 FC03 读取状态，默认 1 秒自动刷新并复用同一连接）。已连接时 IP 与端口锁定，如需更换目标地址请先点击「断开连接」。
   - 在「运行参数设置」可随时修改方案 ID、路由变量编号（2–15）、站号（Unit ID）、远程 I/O 位号以及「启用启动控制」，改动会通过现有 TCP 连接即时生效，无需重新连接也不中断自动刷新。
   - 在「启动任务」中支持添加多条路由值与 IO 通道编号（如 `int 1` / `IntIn 0–15`、`bool 1` / `BitIn 0–255`、`float 0` / `FloatIn 0–31`），系统自动映射为 v2.0.0 Modbus 地址并在确认启动时随工程 ID 一同下发。执行结果列出 FC10 / FC05 请求的目标 IO、寄存器或线圈地址、写入内容和应答情况。
   - 在「手动写入 IO」卡片中，TCP 已连接且非只读模式下可随时按编号向任意 `int`（IntIn 0–15）、`bool`（BitIn 0–255）或 `float`（FloatIn 0–31）写入任意值（不触发启动握手），并记录最近写入明细。

## AGV 站点调用与车辆状态（Flexiv AMR SDK）

基于 [flexivrobotics/flexiv_amr_sdk](https://github.com/flexivrobotics/flexiv_amr_sdk)（SEER AMR 协议）集成，支持以下功能：

- **车辆连接与配置**：在「连接 AGV（TCP）」填写测试车辆 IPv4 与服务端口（默认状态 `19204`、控制 `19205`、导航 `19206`、配置 `19207`、操作 `19210`）维护 TCP 会话，已连接时 IP 与端口锁定（更换需先断开）。常用测试站点（如 `LM1, LM2, AP1`）可在「AGV 站点调用」内随时修改保存，不中断连接。也可通过 `--agv-config agv.local.toml`（参考 [agv.example.toml](agv.example.toml)）在启动时固定 AGV 配置。
- **实时车辆状态监控**（默认 1 秒自动刷新，切换页签或隐藏页面时自动暂停）：
  - **电量与充电**：电量百分比、充放电状态（自动/手动充电）、电压、电流、电池温度
  - **车辆位置与站点**：地图坐标 `(x, y)`、航向角（度/弧度）、定位置信度、定位状态、当前站点与上一站点
  - **安全与导航进度**：物理/驱动/软急停与继电器状态、避障受阻/减速原因及传感器 ID、运行速度、导航任务状态与剩余路径/进度、车辆 ID/型号/当前地图/RoboKit 版本
- **站点调用与导航控制**：
  - 单目标站点（如 `LM2`）调用 **SEER API 3051 固定路径导航**；多目标直连站点（逗号分隔，如 `LM2, LM3`）调用 **SEER API 3066 指定路径导航**。
  - 起始站点留空时自动使用车辆当前站点，无当前站点时自动使用 `SELF_POSITION`。
  - 下发前自动检查急停状态（若物理/驱动/软急停任一激活则拒绝下发），并支持可选的最大线速度、目标朝向角与行驶方向参数，以及运行中的**暂停导航 / 恢复导航 / 取消导航 / 清除错误**控制。

## 下游调用指南：相机与视觉检测 API（Orbbec，统一在 8082）

用 `--managed-api` 启动时，同一个端口 `8082` 提供：

| 入口 | 说明 |
| --- | --- |
| `/docs`、`/openapi.json` | FastAPI 自动文档，列出 `/api/*` 与 `/api/v1/*` 的全部接口，包含查询参数、请求体字段（类型、范围、示例）和响应字段。 |
| `/api/v1/*` | 面向模型 / 下游服务的相机与视觉任务接口（本节） |
| `/api/*`、`/tasks` | 机械臂 / AGV / 队列接口与人工工作台（上文） |
| `/preview` | 人工看画面页面，默认关闭，见「人工预览开关」 |

Orin（`ssh mico`）使用 `~/MDDriver`，指向 `/mnt/nvme/MDDriver`。打开 [工作台](http://192.168.0.13:8082/tasks) 或 [相机预览](http://192.168.0.13:8082/preview)。机械臂默认地址为 `192.168.0.144`，AGV 为 `192.168.0.145`，服务启动后均需手动连接。用 `systemctl --user status mddriver.service` 检查服务。确认任务和设备空闲后可用 `systemctl --user restart mddriver.service` 重启。更新程序时保留本机配置、相机登记、数据库和 systemd 覆盖文件。

相机要求服务用户可访问 `/dev/video*`，且服务环境中能运行 `v4l2-ctl`（Ubuntu 的 `v4l-utils`）。当前 Orin 通过用户级 `mddriver.service.d/video.conf` 设置工具路径和 `--preview-enabled`，重启后自动开放人工预览。服务设置 `OPENCV_VIDEOIO_V4L_SELECT_TIMEOUT=1`，使 OpenCV 在等待一秒无帧后返回。Gemini 2 红外首帧超时时，服务短暂启动同一相机的深度通道并重开红外，最多重试两次。独立部署可按需添加预览选项。手动启动示例

```bash
python -m mddriver --managed-api --listen 0.0.0.0 --port 8082 \
  --robot-config robot.local.toml --agv-config agv.local.toml --cameras-config cameras.json
```

下文示例使用：

```bash
MD_API=http://192.168.0.13:8082
```

### 相机与序列号

相机按序列号（SN）登记在 `cameras.json`，更换线或 USB 口后按 SN 自动找回（`/dev/video*` 编号会变）。所有 `{id}` 既可用名称，也可用 SN。

| 名称 | SN | 型号 |
| --- | --- | --- |
| `Head` | `CPC2963000LL` | Gemini 336L（当前 USB 2.0，480M） |
| `left` | `AY3794301SE` | Gemini 2 |
| `right` | `AY379430132` | Gemini 2 |

### 相机接口

| 方法和路径 | 说明 |
| --- | --- |
| `GET /api/v1/cameras` | 相机列表：`name`、`serial`、`online`、`usb_path`、`speed_mbps`，以及各路流（`rgb` / `depth` / `ir`）当前分辨率、帧率、可选模式、`running`、`clients`。 |
| `POST /api/v1/cameras/rescan` | 重新扫描 USB 设备。 |
| `POST /api/v1/cameras/{id}/mode` | `{"kind":"rgb","width":1280,"height":720,"fps":15}`。设置并记住分辨率与帧率，不支持的组合返回 400。 |
| `POST /api/v1/cameras/{id}/alias` | `{"name":"left"}`。修改名称（唯一）。 |
| `GET /api/v1/cameras/{id}/photo?kind=rgb` | 请求之后新拍的一张干净 JPEG。响应头 `X-Timestamp-Ms`（拍摄毫秒时间戳）、`X-Camera`。`kind` 为 `rgb`、`depth` 或 `ir`。 |
| `GET /api/v1/cameras/{id}/stream?kind=rgb` | 干净的 MJPEG（`multipart/x-mixed-replace; boundary=frame`），每帧带 `X-Timestamp-Ms`。断开后相机自动释放。 |
| `POST /api/v1/cameras/{id}/burst` | 带时间戳的 JPEG 帧包 zip。请求体可省略，字段 `kind`（默认 `rgb`）、`duration_sec`（默认 2.5，0.1–10）、`pre_roll_sec`（默认 0，0–3，取触发前已缓存的帧）、`max_frames`（默认 120，1–300）。响应头 `X-Capture-Id`、`X-Frame-Count`。 |

zip 内容：`manifest.json` 和 `frames/<序号>_<毫秒时间戳>.jpg`。`manifest.json` 含 `camera`、`serial`、`kind`、`width`、`height`、`trigger_ts_ms`、`capture_ts_ms`、`start_ts_ms`、`end_ts_ms`、`frame_count`、`frames[]`（`index`、`ts_ms`、`offset_ms`、`file`）、`button_pressed_ts_ms` 等。`burst` 得到的 `X-Capture-Id` 可通过 `GET /api/v1/captures/{capture_id}` 再取。相机空闲约 3 秒后自动释放。

```bash
curl -fsS "$MD_API/api/v1/cameras"
curl -fsS -o head.jpg -D - "$MD_API/api/v1/cameras/Head/photo"
curl -fsS -X POST -H 'Content-Type: application/json' \
  -d '{"duration_sec":2.5,"pre_roll_sec":0.5}' -o right.zip "$MD_API/api/v1/cameras/right/burst"
```

### 人工预览开关

`GET /api/preview/state` 返回 `{"ok":true,"enabled":false,"viewers":0,"cameras_online":3,"cameras_available":true}`。`POST /api/preview/state` 传 `{"enabled":true}` 或 `{"enabled":false}`。默认关闭以节省带宽；关闭时 `/preview/*` 返回 503 并立即断开已打开的预览流，**不影响** `/api/v1/*`。`/tasks` 页面「人工视频预览」可手动开关，`/preview` 支持 SN 命名、RGB / 深度 / 红外切换、分辨率选择和单路最大化。

### 视觉任务（机器人拍照闭环）

下游可选择 [Webhook 通知](DOWNSTREAM.md#2-接收事件)、SSE 或 GET 查询。回调 HTTP 2xx 仅确认已接收事件。收照确认和模型判定继续使用原有接口。

适用于机器人 **程序 11（按盘上按钮）** 和 **程序 12（视觉拍照检测）**，均绑定 `LM1`。流程：下游提交任务 → 服务调度机器人（必要时先 IDLE、导航到 `LM1`）→ 机器人到位给出信号 → 服务拍照 → 下游确认收到照片并给出判定 → 服务按判定控制机器人。任务进入与普通队列相同的任务队列（`/api/tasks`、`/tasks` 可见，也可暂停 / 取消）。

| 方法和路径 | 说明 |
| --- | --- |
| `POST /api/v1/vision-tasks` | 提交任务，返回 `202`、`task_id`、`status_url`。 |
| `GET /api/v1/vision-tasks/{task_id}` | 查询任务。`?wait_state=<阶段>&timeout=<秒，最大 60>` 为长轮询：到达该阶段或任务结束即返回（异步等待，不占工作线程）。 |
| `GET /api/v1/vision-tasks/{task_id}/events` | SSE（`text/event-stream`）：连接后先推一次 `vision_task` 事件，之后每次阶段 / 抓拍 / 判定变化都推送，任务结束后服务端自动关闭；每 15 秒一条 `: keepalive`。 |
| `GET /api/v1/events` | SSE 总事件流（`/tasks` 页面使用）：先推 `snapshot`，之后推 `queue`、`vision_task`、`preview`、`task_report`、`robot`、`agv`。 |
| `POST /api/v1/vision-tasks/{task_id}/ack` | `{"capture_seq":1,"received":true}`，确认是否收到照片。 |
| `POST /api/v1/vision-tasks/{task_id}/decision` | `{"capture_seq":1,"action":"pass","reason":"…"}`，给出判定。 |
| `GET /api/v1/captures/{capture_id}` | 该次抓拍的 zip（同 `burst`）。响应头 `X-Capture-Ts-Ms`、`X-Button-Pressed-Ts-Ms`。 |
| `GET /api/v1/captures/{capture_id}/manifest` | 抓拍的 `manifest.json`。 |
| `GET /api/v1/captures/{capture_id}/photo` | 抓拍的代表帧 JPEG（触发后第一帧），带同样的时间戳响应头。 |

`POST /api/v1/vision-tasks` 请求体（未知字段返回 422）：

| 字段 | 类型 / 范围 | 说明 |
| --- | --- | --- |
| `confirmed` | `true`（必填） | 确认现场允许执行 |
| `program_id` | `11` 或 `12`（必填） | 程序 |
| `int2` | 1–2 | 程序 11 的盘号（必填）；程序 12 不接受 |
| `int3` | `1` / `2` | 程序 12：`1` 开关机拍照（默认），`2` stage 放入检测拍照 |
| `force_calibration` | 布尔，默认 `false` | 在已标定的 `LM1` 也强制本次启动写 `BitIn12=True`。**AGV 每移动一次后，下一个程序启动时总会自动标定一次**，与此参数无关 |
| `callback_url` | 可选，服务端允许的完整 URL | 按任务接收通知，详见 [回调协议](DOWNSTREAM.md) |
| `request_id` | 1–128 字符 | 幂等重试：相同 `request_id` 和参数返回原任务，参数不同返回 409 |
| `max_attempts` | 1–10，默认 3 | 程序 11 重按按钮 / 程序 12 开关机重试的最大次数 |
| `max_reshoots` | 0–10，默认 5 | 同一拍照位未收到照片时的最大原地重拍次数 |
| `decision_timeout_sec` | 1–600，默认 60 | 等待下游确认与判定的时限；超时任务失败，机器人保持在拍照位 |
| `trigger_timeout_sec` | 5–600，默认 120 | 等待机器人到位信号的时限 |
| `duration_sec` / `pre_roll_sec` / `max_frames` | 0.2–10 / 0–3 / 1–300，默认 2.5 / 0.5 / 120 | 每次抓拍的采集时长、触发前缓存时长、最多帧数 |
| `pulse_seconds` | 0.05–5，默认 0.8 | `BitIn20` / `BitIn21` 写 1 的保持时间，之后一律写回 0 |
| `power_int2` | `0` / `1`，默认 1 | 开关机重试时程序 2 的参数（1 开机，0 关机） |

任务的 `stage`：`queued` → `starting` → `waiting_capture_trigger` → `capturing` → **`awaiting_receipt`** → **`awaiting_decision`** → （`retrying`）→ `completed` / `failed` / `unknown` / `cancelled`。查询响应常用字段：

| 字段 | 说明 |
| --- | --- |
| `stage`、`message`、`finished` | 当前阶段、说明、是否已结束 |
| `capture_seq` | 当前抓拍序号，`/ack`、`/decision` 必须带上，不匹配返回 409 |
| `awaiting_receipt` / `awaiting_decision` / `photo_received` | 是否在等确认收照 / 等判定 / 当前照片是否已确认 |
| `allowed_actions` | 当前可用的判定 |
| `current_capture`、`captures[]` | 抓拍记录，见下表 |
| `decisions[]` | 已收到的判定 |
| `verdict` | 结束时的结论：`pass` 或 `stage_error` |
| `task` | 队列中的任务状态（`state`、`message`） |

抓拍记录 `current_capture`：`capture_id`、`capture_seq`、`attempt`、`camera`、`trigger_bit`、`frame_count`、`received`、`zip_url`、`manifest_url`、`photo_url`，以及用于**判断灯没亮是不是因为拍晚了**的时间戳（毫秒 Unix 时间）：

| 字段 | 含义 |
| --- | --- |
| `button_pressed_ts_ms` | 服务看到 `BitOut30` 上升沿（机器人按下按钮）的时间。**没有新的上升沿时为 `null`**，服务不会猜时间 |
| `trigger_ts_ms` | 看到 `BitOut21/22/23`（到位）并开始采集的时间 |
| `capture_ts_ms` | 代表帧的真实拍摄时间 |
| `press_to_trigger_ms` / `press_to_capture_ms` | 按下到触发 / 到真实拍摄的间隔（毫秒） |
| `start_ts_ms` / `end_ts_ms` | 帧包内第一帧 / 最后一帧时间 |

按钮指示灯只闪 1–2 秒，`press_to_capture_ms` 明显超过该时间时，应视为拍晚而不是没按到。

**收照确认与原地重拍**：拍照后机器人保持在拍照位，任务进入 `awaiting_receipt`。下游调用 `/ack`：`received: true` 进入 `awaiting_decision`；`received: false` 则服务在同一位置原地重拍（`capture_seq` 加 1，保留原 `button_pressed_ts_ms`，最多 `max_reshoots` 次，用完任务失败并保持机器人在拍照位）。也可跳过 `/ack` 直接 `/decision`，视为已收到。

**判定 `action`**（`/decision`，用 `allowed_actions` 查看当前可用项）：

| 场景 | `action` | 服务动作 | 结果 |
| --- | --- | --- | --- |
| 开关机（程序 12，`int3=1`）按到了 | `pass` | 写 `BitIn20` 脉冲，机器人正常结束 plan 12 | `completed`，`verdict=pass` |
| 开关机没按到 | `retry_power`（别名 `retry_action`） | 写 `BitIn20` 结束 plan 12 → 重新力控标定（`BitIn12`）→ 执行程序 2（电源）→ 重跑程序 12。受 `max_attempts` 限制。可带 `param`：`0` 重试关机、`1` 重试开机，覆盖任务的 `power_int2`；其他值返回 400 | 最终 `completed` 或 `failed` |
| 盘按钮（程序 11）按到了 | `pass` | 写 `BitIn20` 脉冲，机器人正常结束 | `completed`，`verdict=pass` |
| 盘按钮没按到 | `retry_button`（别名 `retry_action`） | **不结束 plan**，写 `BitIn21` 脉冲让机器人重按；等 `BitOut21/22/23` 撤销后再次触发，并重新记录 `BitOut30` 时间。受 `max_attempts` 限制 | 继续等待下一次抓拍 |
| stage 放置（程序 12，`int3=2`）有问题 | `stage_error`（别名 `handover`） | 写 `BitIn20` 脉冲，正常结束 plan 12，**队列不暂停**，由下游排布后续任务 | `completed`，`verdict=stage_error` |
| stage 放置没问题 | `pass` | 写 `BitIn20` 脉冲，正常结束 | `completed`，`verdict=pass` |
| 任何场景，需要重新拍 | `retry_capture`（别名 `reshoot`） | 同一位置原地重拍（等同 `/ack` 的 `received:false`） | 新的 `capture_seq` |
| 任何场景，终止 | `fail` / `abort` | **不写 `BitIn20`**，机器人保持在拍照位 | `failed`，队列暂停，需现场处理 |

所有正常结束 plan 的场景都会返回 `BitIn20 = True`。不支持的 `action` 返回 400，新请求与当前 `capture_seq` 或阶段不匹配时返回 409。已成功的同一 ACK 或判定在视觉记录保留期间可原样重试，返回首次结果。冲突判定返回 409。

**示例 1：程序 11（2 号盘按按钮）**

```bash
J='Content-Type: application/json'
TASK=$(curl -fsS -X POST -H "$J" "$MD_API/api/v1/vision-tasks" \
  -d '{"confirmed":true,"program_id":11,"int2":2}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["task_id"])')

# 等待拍照完成
curl -fsS "$MD_API/api/v1/vision-tasks/$TASK?wait_state=awaiting_receipt&timeout=60"
# 取到 current_capture.photo_url / zip_url 后确认收到
curl -fsS -X POST -H "$J" "$MD_API/api/v1/vision-tasks/$TASK/ack" -d '{"capture_seq":1,"received":true}'
# 模型判断灯没亮（按钮没按到）→ 让机器人重按；按到了则 action 用 pass
curl -fsS -X POST -H "$J" "$MD_API/api/v1/vision-tasks/$TASK/decision" \
  -d '{"capture_seq":1,"action":"retry_button","reason":"LED off"}'
# 重按后会产生 capture_seq=2，再次 wait_state=awaiting_receipt，之后 pass
curl -fsS -X POST -H "$J" "$MD_API/api/v1/vision-tasks/$TASK/decision" -d '{"capture_seq":2,"action":"pass"}'
curl -fsS "$MD_API/api/v1/vision-tasks/$TASK?wait_state=completed&timeout=60"
```

**示例 2：程序 12 stage 检测发现放置有问题**

```bash
TASK=$(curl -fsS -X POST -H "$J" "$MD_API/api/v1/vision-tasks" \
  -d '{"confirmed":true,"program_id":12,"int3":2}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["task_id"])')
curl -fsS "$MD_API/api/v1/vision-tasks/$TASK?wait_state=awaiting_receipt&timeout=60"
curl -fsS -X POST -H "$J" "$MD_API/api/v1/vision-tasks/$TASK/decision" \
  -d '{"capture_seq":1,"action":"stage_error","reason":"plate not seated"}'
# 任务完成且队列不暂停：verdict=stage_error，随后由下游提交后续任务
curl -fsS "$MD_API/api/v1/vision-tasks/$TASK?wait_state=completed&timeout=60"
```

提示：长轮询每次最多等 60 秒，到期返回当前状态，客户端应循环；`finished: true` 时结束。

### 机器人 Modbus TCP 握手信号

视觉信号不占用 `HR 4` 启动控制字：`BitIn20/21` 用 FC05 单线圈（`64 + 位号`）写入，`BitOut` 在已有的 HR 202–219 FC03 批量读取中。

| 信号 | 方向 | 地址 | 含义 |
| --- | --- | --- | --- |
| `BitOut30` | 机器人 → 服务 | HR 203 bit 14 | 已按下按钮；上升沿记录 `button_pressed_ts_ms` |
| `BitOut21` / `BitOut22` / `BitOut23` | 机器人 → 服务 | HR 203 bit 5 / 6 / 7 | left / Head / right 相机到位，可拍照 |
| `BitIn12` | 服务 → 机器人 | 线圈 76 | 启动程序时写入：`True` 表示需要力控标定（AGV 移动后一次、`force_calibration`、开关机重试） |
| `BitIn20` | 服务 → 机器人 | 线圈 84 | 拍照流程正常结束，机器人可离开拍照位继续 plan；不写则保持在拍照位 |
| `BitIn21` | 服务 → 机器人 | 线圈 85 | 仅程序 11：重新按按钮 |

`BitIn20` / `BitIn21` 写 1 保持 `pulse_seconds`（默认 0.8 秒）后**一律写回 0**；任务开始、结束、失败、被停止时也会复位为 0。程序 12 的 `int3` 通过 `IntIn3`（HR 26–27）下发。

### 错误码

| 状态码 | 含义 |
| --- | --- |
| 400 | 参数不合法，或该程序不接受此 `action` |
| 404 | 相机、任务或抓拍不存在（任务 / 抓拍仅保留最近一部分） |
| 409 | 阶段不对、`capture_seq` 不匹配、队列冲突、`request_id` 被其他任务使用 |
| 422 | 请求体字段缺失、类型错误或包含未知字段 |
| 503 | 相机离线 / 打开失败、未配置相机服务，或人工预览已关闭 |

照片归档与 RTSP/H.264 暂未实现。

## 保持寄存器地址

以下为 [flexiv_modbusTcp-IO_v2.0.0_2026-05-11.xlsx](flexiv_modbusTcp-IO_v2.0.0_2026-05-11.xlsx)（New GPIO Protocol v2.0）的十进制零基地址。每个保持寄存器为 16 位，同一数值地址在读（T→O）、写（O→T）方向代表不同数据。[完整寄存器地址表](Modbus寄存器地址表.csv)

| 数据 | 机器人输出给工作台 · FC03 读（T→O） | 工作台输入给机器人 · FC10 写（O→T） |
| --- | --- | --- |
| 头部（序列号 / 版本 / 错误码 / GPIO / 安全板） | 0–13 | — |
| 保留（Reserved0） | 14–17 | — |
| 机械臂 1（关节 / TCP 位姿 / 速度 / 力与力矩 / 合力） | 18–97 | — |
| 外部轴位置（6 × float） / 保留（Reserved1） | 98–109 / 110–121 | — |
| 机械臂 2（同机械臂 1 布局） | 122–201 | — |
| BubDO 数字输出 / 输出掩码 | — | 0–1 / 2–3（FC05/0F 线圈 0–63） |
| Bit（256 路） | 202–217（FC01 线圈 0–255） | 4–19（FC05/0F 线圈 64–319） |
| Int（16 个，int32） | 218–249 | 20–51 |
| Float（32 个，float） | 250–313 | 52–115 |
| 保留（Reserved） | 314–569 | 116–371 |

- BitOutN 在 `202 + N // 16`（HR 202–217），BitInN 在 `4 + N // 16`（HR 4–19），字内位号均为 `N % 16`，最低位编号 0。连接、手动刷新、自动轮询及启动握手每次采样只发一条 FC03：从 HR 202 连读 18 个字（HR 202–219）。前 16 个字覆盖全部 256 个 BitOut，末两字（HR 218–219）是工程 ID（IntOut0）。
- IntInN 的地址固定为 `20 + 2 × N` 和后续一字（共 16 个，`N = 0–15`），低字在前，无需单独配置整数起始地址。工程 ID 使用 IntIn0（HR 20–21）；IntIn2 在 HR 24–25；默认路由使用 IntIn3（HR 26–27）。
- FC10 整字写入。工作台为每个涉及的控制字（HR 4–19 内）组装 16 位值，各握手信号在同一字中合并，其余位写 0（不会触碰 HR 0–3 的 BubDO 区域）。FC03 反馈区提供机器人输出，不能据此还原 PLC 发给机器人的输入字。

在 Elements 打开「监视 → I/O → Modbus TCP → 编辑端口」可选择显示的 BitIn 和 BitOut。工作台的状态卡标出每个反馈的寄存器、字内位号和原始位值；急停反馈为低电平有效。详情见手册第 6.2.1 节。[Flexiv Elements 用户手册 V3.9](<Flexiv Elements 用户手册_V3.9_zh-CN.pdf>)

刷新失败时，页面显示“当前反馈未知”和读取错误，并用灰色保留本页上次成功读取的值、时间及原始寄存器。收到与请求匹配的 Modbus 异常应答时保留 TCP 连接，下一轮自动或手动刷新会复用它。超时、连接中断或回包不匹配时，需要重新连接。启动须先取得有效反馈。

页面隐藏、启动握手或断线时暂停面板轮询。多个页面同时查看同一连接时共享一秒内的采样，采样时间随原始读数一起显示。

## 启动握手

工作台按 Elements V3.9 手册第 9.1.4.3 节（PDF 第 150 页）执行握手，具体位号随现场绑定配置。

1. 读远程模式、急停和执行状态，建立控制字的已知初始值，给清除错误信号一个上升沿。
2. 获得无故障反馈后按需使能电机，等待电机打开和程序请求。
3. 用 FC10 写入工程 ID 和路由值，等待至少 50 ms，复核程序请求仍有效。确认程序只置位一次，保持至少 120 ms。若启动前或确认前读到的已是目标 ID，保持至少 200 ms，避免旧回读让确认脉冲提前结束。
4. 保持时间到达后再次读取 IntOut0，匹配后撤下确认信号，等待至少 80 ms。置位允许运动至少 100 ms 后再次核对工程 ID 和机器人状态，再给启动程序一个上升沿。只有同时读到程序运行和目标 ID，才报告启动成功。

这些时间是 MDDriver 从写应答起算的最短等待时间，实际还包含通信耗时。等待中持续核对远程模式、电机、急停、故障及运行和暂停状态。撤下确认后若 ID 变化，取消本次启动。相同 ID 不要求先变为 0，也不会写入临时 ID 或自动补发启动信号。

启动结果以机器人反馈判定。写应答的地址和字数可在「执行结果」核对。控制结果未确认时，应用锁定后续启动，需在现场核对机器人及控制输入后恢复。

## 使用 TOML 配置

1. 将 `robot.example.toml` 复制为 `robot.local.toml`，核对机器人地址、整数字起点和远程 I/O 绑定。
2. 执行 `uv run --locked python -m mddriver --robot-config robot.local.toml`，用「刷新状态」核对反馈。
3. 示例配置已设 `exclusive_control_word = true`。确认相关整字由工作台独占且其余位可清零后，在上一步命令末尾加入 `--enable-start`，启动带控制权限的服务。

## 本机验证

从源码目录运行以下检查。Node.js、npm 和类型声明只用于开发，现场运行与工作台升级不依赖它们。

```bash
uv run --locked --with ty==1.5.0 ty check --error-on-warning
npm ci --ignore-scripts
npm run typecheck
uv run --locked python -m unittest discover -s tests -v
```

测试目录内的本机 Modbus TCP 从站用于核对请求和握手反馈。`flexiv_amr` 没有 macOS wheel，依赖它的测试在 Mac 上会跳过；`tests/test_fastapi_sse.py` 使用 `tests/fake_amr_sdk.py` 替身，在任何平台都能运行。

## Linux 离线部署包

部署目标是 Linux（x86_64 或 aarch64，glibc）。在有网络的机器上制作一次：

```bash
./deploy/linux/package.sh              # 两种架构，输出 dist/mddriver-linux/ 与 dist/mddriver-linux.tar.gz
./deploy/linux/package.sh --arch aarch64   # 只打 Orin 等 aarch64 机器
```

打包脚本按 `uv.lock` 锁定的版本和 SHA-256 下载全部依赖（`fastapi`、`uvicorn`、`starlette`、`pydantic` 及 `pydantic_core`、`anyio`、`numpy`、`opencv-python-headless`、`pymodbus` 等，Python 3.12 的 manylinux 版本），再从 `flexiv_amr_sdk` v1.0.1 发布页取 `flexiv_amr` wheel，并取 CPython 3.12 独立运行时。下载缓存在 `wheels/`、`runtime/`（均不入 git），再次打包会复用。

把 `dist/mddriver-linux.tar.gz` 拷到目标机器解压，核对 `robot.local.toml`、`agv.local.toml`、`cameras.json` 后执行 `./start.sh`：脚本离线建好本地 Python 环境（依赖更新后自动重建）并以 `--managed-api --listen 0.0.0.0 --port 8082` 启动。
