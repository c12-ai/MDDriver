# MDDriver · Flexiv 机械臂与 AGV 控制

详细系统设计、协议映射、并发与安全架构见 [技术架构说明文档](ARCHITECTURE.md)。

## 流程 API

Mac 本机访问 `http://127.0.0.1:8082`。局域网设备使用 Mac 当前的 IPv4 地址和 `8082` 端口。服务监听 `0.0.0.0`，切换网络后更新客户端使用的地址即可。流程 API 使用 HTTP，当前无需鉴权。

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

| 方法和路径 | 请求与结果 |
| --- | --- |
| `POST /api/tasks` | 登记单条任务，返回 `202`、`task` 和相对地址 `status_url`。任务含 `id`、`kind`、`parameters`、`state` 和 `message`。 |
| `GET /api/tasks` | 返回执行中任务 `active`（无任务时为 `null`）、等待列表 `pending`、最近结束记录 `history`，以及 `paused` 和 `pause_reason`。 |
| `GET /api/tasks/{task_id}` | 查询单条任务，返回 `task`、队列的 `paused` 和 `pause_reason`。任务 ID 不存在或已超出保留范围时返回 `404`。 |
| `POST /api/tasks/reorder` | `{"expected_order":["id-A","id-B"],"task_ids":["id-B","id-A"]}`。分别传入读取时和调整后的完整等待顺序，使用 `pending` 中的实际 ID。等待队列已变化时，返回 409，重新读取后再调整。 |
| `POST /api/tasks/cancel` | `{"task_id":"id-A"}`。取消指定的等待任务，记录为 `cancelled`。 |
| `POST /api/tasks/pause`、`POST /api/tasks/resume` | 传 `{}` 暂停或恢复调度。暂停期间，已在 `active` 的任务可以继续执行至结束。 |
| `POST /api/tasks/recover` | 现场核对后，取消所有等待任务，清除软件控制锁和暂停原因。请求与条件见下文。 |

队列操作成功后返回更新后的队列视图。机械臂与 AGV 一次共用一个执行名额，最多有 100 条未结束任务，最近结束记录最多保留 30 条。服务重启时队列和记录清空。

轮询单条任务时，将下发回执里的 `status_url` 拼到服务地址后。`task.state` 为 `queued` 时表示等待，`running` 包括联锁检查、IDLE、导航及实际动作，`task.message` 显示当前步骤。收到 `completed`、`failed`、`unknown` 或 `cancelled` 时可结束轮询。`failed` 或 `unknown` 会暂停调度并保留后续任务。启动前发现设备未连接或配置变更等情况时，任务可留在 `pending` 并暂停调度。先查看 `message`、`pause_reason` 和现场反馈，再决定调整队列或恢复调度。

```bash
curl -fsS "$MD_API/api/tasks/<task_id>"
```

### 清空等待任务并恢复控制

出现「控制结果未确认」时，先在现场核对机械臂控制输入、盘的位置和两台设备是否停稳，再在 `/tasks` 的「任务队列」点击「清空任务并恢复」。恢复时读取实时反馈，要求机械臂处于远程模式、无故障、无急停且无程序运行或暂停。AGV 须结束导航、停稳、定位有效且无急停。若现场确有设备故障，先在设备端处理。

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

`program_id` 通过 `IntIn0` 写入工程 ID，`int2` 写入 `IntIn2`。程序 1 可省略 `int2`。程序 2 的 `int2` 为 `0`（关机）或 `1`（开机），省略时按 `1` 写入。程序 3–11 的 `int2` 必填，使用 1–18 的盘号。程序 6 检查长边翻转能力（1、2、3 号盘），程序 7 检查 Rz 旋转能力（13、15、17 号盘），程序 11 检查按钮能力（1、2 号盘）。用 `/api/plates` 获取可用能力。[测试盘统计 PDF](<测试盘统计-PDF.pdf>)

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

使用 `/api/config` 或 `/api/agv/config` 返回的整数 `connection_id` 作为对应设备的版本号。连接、设置和断开成功后，使用响应中的 `config.connection_id` 发下一次请求。版本不匹配时返回 409，重新读取对应配置。API 修改即时生效，若要在重启后继续使用，更新启动时加载的 `robot.local.toml` 或 `agv.local.toml`。

下面的 `101`、`102` 是示例版本。执行前替换为实际版本，并核对地址及参数。

| 请求 | JSON 请求体或字段 |
| --- | --- |
| `POST /api/connection` | `{"connection_id":101,"host":"192.168.1.199","port":502}`，可选 `unit_id`。建立连接或切换地址。 |
| `POST /api/agv/connection` | `{"connection_id":102,"host":"192.168.1.110"}`，可选 `status_port`、`control_port`、`navigation_port`、`config_port`、`operation_port`。 |
| `POST /api/settings` | `{"connection_id":101,"exclusive_control_word":true}`。首次部署或更换机械臂地址后，先核对 I/O 绑定与控制字独占，再按需启用。 |
| `POST /api/agv/settings` | `{"connection_id":102,"stations":["LM1","LM4","LM6"]}`。提交完整常用站点列表。 |
| `POST /api/disconnect`、`POST /api/agv/disconnect` | `{"connection_id":101}` 或 `{"connection_id":102}`，使用对应设备版本。 |

既有客户端可在队列空闲时直接下发。`POST /api/programs/start` 使用 `{"connection_id":101,"program_id":3,"int2":2,"confirmed":true}`，经过联锁后返回 `outcome: "started"`。`POST /api/agv/navigate` 使用 `{"connection_id":102,"target_ids":["LM6"],"confirmed":true}`，车辆接收导航后返回 `outcome: "dispatched"`。若单站点导航的目标已是当前站点，直接调用返回 400。收到启动或派发响应后，继续查询设备反馈确认动作完成。跨站启动可能等待 IDLE 和到站，客户端需为这些步骤留足超时。

`GET /api/tasks/current` 返回当前或最近一次直接下发的 `task`，包括 `path`、`message`、`http_status` 和 `outcome`。请求处理中 `http_status` 为 `null`。客户端断开后仍可查询。需要按 ID 查询到动作结束时，使用 `POST /api/tasks` 提交并轮询返回的 `status_url`。

`POST /api/agv/control` 使用 `{"connection_id":102,"action":"pause"}` 向 AGV 发送导航控制。`action` 可为 `pause`、`resume`、`cancel` 或 `clear_errors`。队列调度的暂停与恢复使用 `/api/tasks/pause` 和 `/api/tasks/resume`。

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
3. 用 FC10 分别写入工程 ID 和路由值，给确认程序信号一个上升沿。用 FC03 读取 IntOut0，等待工程 ID 回读与所选 ID 一致。
4. 保持允许运动为 1，给启动程序信号一个上升沿，取得程序运行反馈后释放启动信号。路由分支由机器人方案读取对应 IntIn 并决定。

启动结果以机器人反馈判定。写应答的地址和字数可在「执行结果」核对。控制结果未确认时，应用锁定后续启动，需在现场核对机器人及控制输入后恢复。

## 使用 TOML 配置

1. 将 `robot.example.toml` 复制为 `robot.local.toml`，核对机器人地址、整数字起点和远程 I/O 绑定。
2. 执行 `uv run --locked python -m mddriver --robot-config robot.local.toml`，用「刷新状态」核对反馈。
3. 确认相关整字由工作台独占且其余位可清零后，将 `exclusive_control_word` 设为 `true`，在上一步命令末尾加入 `--enable-start`，启动带控制权限的服务。

## 本机验证

```bash
uv run --locked python -m unittest discover -s tests -v
```

测试目录内的本机 Modbus TCP 从站用于核对请求和握手反馈。
