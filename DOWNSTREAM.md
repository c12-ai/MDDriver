# MDDriver 下游接入指南

## 接入顺序

调度系统可使用短 HTTP 请求完成任务提交、收照和判定。MDDriver 主动向调度系统发送通知。任务执行不依赖持续打开的 SSE 连接。接收端无法提供回调地址时，仍可使用原来的 GET、长轮询和 SSE。

1. 在下游实现接收 JSON 的 POST 接口。确认从运行 MDDriver 的主机能访问这个地址。
2. 在服务端将 [webhook.example.toml](webhook.example.toml) 复制为 `webhook.local.toml`，设置 `urls`。地址必须逐字匹配，包含协议、端口、路径和尾部斜线。只接受 HTTP 或 HTTPS，不支持凭据、查询参数或 URL 片段。生产环境优先使用 HTTPS 和签名。
3. 在原有启动参数后追加 `--webhook-config webhook.local.toml`。E350 可独立从工作台配置，启动时自动读取工作目录下已有的 `e350.local.toml`，也可用 `--e350-config` 指定其他配置文件。两者均需 `--managed-api`。相对数据库路径按对应配置文件目录解析。每个数据库只供一个服务进程使用，所在目录需要读写权限。
4. 查看 `/docs` 的两个任务提交接口及各自的 Callbacks。未启用回调服务时，省略 `callback_url` 可沿用旧流程。带上未启用或不在名单中的地址会被拒绝。

Linux 离线包可将上述参数传给 `./start.sh`。仓库的 `start_service.sh` 直接启动 Python 时会识别项目根目录下这两个 local 文件。由 systemd 用户单元启动时，应在该单元的启动参数中配置。不要让多个实例同时控制同一套设备。

## 1. 提交一次任务

以下是请求体示例。提交会调度设备，只在已核对设备、工位和现场条件后执行。示例回调地址对应下游与 MDDriver 同机的情况。

普通任务使用 `POST /api/tasks`。

```json
{
  "kind": "program", "program_id": 3, "int2": 1, "confirmed": true,
  "request_id": "work-20261221-001-pick",
  "callback_url": "http://127.0.0.1:9100/md/events"
}
```

视觉任务使用 `POST /api/v1/vision-tasks`。

```json
{
  "program_id": 12, "int3": 1, "confirmed": true,
  "request_id": "work-20261221-001-photo",
  "callback_url": "http://127.0.0.1:9100/md/events",
  "decision_timeout_sec": 60
}
```

- HTTP 202 表示任务已登记。普通任务读取 `task.id`，视觉任务也可直接读 `task_id`。保存 `status_url`。启用回调的任务另有 `callback_enabled: true` 与 `delivery_url`。所有相对路径都拼接到 MDDriver 服务地址。
- 首次提交就生成唯一 `request_id`，长度 1–128。应先在下游保存该编号，因为通知可能先于 202 响应到达。丢失回执时，同一业务请求原样重试。若请求编号已绑定其他参数、任务类型或回调地址，返回 409。
- 普通内存去重覆盖活动、等待及最近 30 条历史任务。带回调的请求编号另存 SQLite。任务离开内存后，原编号再次提交会返回 409 和原任务编号，避免重复动作。此时查询投递记录并核实实际结果。请勿自动换编号重发。
- 直接控制接口（例如 `/api/programs/start`）不提供任务回调和上述幂等保证。对结果未知的写操作，不自动重发。

## 2. 接收事件

请求头包含 `Content-Type: application/json`、`Connection: close`、`webhook-id` 和 `webhook-timestamp`（本次发送的 Unix 秒）。启用签名后还会收到 `webhook-signature`。以下为抓拍就绪通知节选。

```json
{
  "event": "vision.capture_ready",
  "event_seq": 3,
  "task_id": "task-001",
  "request_id": "work-20261221-001-photo",
  "kind": "vision",
  "occurred_at": 1797840000.1,
  "deadline": 1797840060.1,
  "stage": "awaiting_receipt",
  "attempt": 1,
  "capture_seq": 1,
  "current_capture": {
    "capture_id": "capture-001",
    "photo_url": "/api/v1/captures/capture-001/photo",
    "zip_url": "/api/v1/captures/capture-001"
  },
  "allowed_actions": ["pass", "retry_power", "retry_capture", "fail", "abort"]
}
```

| 事件 | 下游操作 |
|---|---|
| `task.queued` | 登记任务或更新其重新等待的状态。查看队列暂停原因 |
| `task.started` | 已进入执行线程，包含设备和联锁预检。设备不一定已开始运动 |
| `vision.capture_ready` | 按本次 `capture_seq` 下载照片并处理 |
| `vision.awaiting_decision` | 已确认收照，继续原判定工作，避免重复推理 |
| `vision.retrying` | 正在重试动作，等新的抓拍就绪事件 |
| `task.completed` | 查看 `state`、`message` 和视觉任务的 `verdict`，其中 `stage_error` 需下游安排后续处理 |
| `task.failed`、`task.cancelled`、`task.unknown` | 任务已结束，核对设备和队列。结果未知时需现场确认 |

**接收端应先校验并可靠保存通知，再快速返回 2xx。** 可用数据库唯一键 `webhook-id` 防止重复处理，将保存事件与登记后台处理任务放在同一事务。已保存的重复通知直接返回 204。不要在 HTTP 响应里等待图片下载或模型推理。

同一事件重试时 ID、正文及 `event_seq` 不变。序号在每条任务内从 1 递增，区分于 SSE 全局序号和抓拍编号。退避期间后续事件可先到，遇到缺号、迟到或重连时，立即 GET `status_url` 对账。终态不回退，对同一抓拍只执行一次有效的业务处理。若没有收到通知，等待中的任务仍建议每隔 2–5 秒主动补查，短判定窗口需进一步缩短间隔。

### 签名与重试

在服务配置中指定 `signing_key_env` 后，MDDriver 从指定环境变量读取双方约定的原始 UTF-8 密钥（至少 32 字节）。正文必须按网络收到的原始字节校验，不要先解析为 JSON 再序列化。对 `webhook-id`、英文句点、`webhook-timestamp`、英文句点、原始正文依次拼接，计算 HMAC-SHA256，标准 Base64 编码后加上前缀 `v1,`。接收端使用恒定时间比较，检查发送时间与本机时钟的偏差，拒绝缺失或无效的签名。启用该选项时所有目标共用同一签名密钥。

默认连接超时 1 秒，响应读取超时 2 秒。首次立即尝试，连接失败、超时、HTTP 408、429 或 5xx 按 0.5、1、2、4、8 秒退避，附加 ±20% 抖动，最多共 6 次。数字形式的 Retry-After 参与计算，上限 300 秒。其他非 2xx 响应记为失败，禁用重定向。短连接每次独立建立和关闭。重试仅投递通知。

`GET /api/tasks/{task_id}/deliveries` 返回 `deliveries`，按任务序号排列。每项包含 `webhook_id`、`event_seq`、`event`、`attempts`、`last_result`、`deadline` 和 `status`。状态有 `pending`、`sent`、`expired`、`failed`。404 表示无此投递记录。重试耗尽后以查询结果和现场反馈处理，不保证每条通知最终到达。

## 3. 处理视觉判定

1. GET 通知中 `current_capture.photo_url` 或 `zip_url`。下载失败时先重试下载，核对当前任务和抓拍编号。抓拍数据仅在内存中短期保留。
2. 确认收到照片后 POST `/api/v1/vision-tasks/{task_id}/ack`，正文为 `{"capture_seq":1,"received":true}`。只有确需原地重拍时才传 `false`。Webhook 收到 2xx 不会确认照片，也不会指示机器人离开。
3. 按 `allowed_actions` 选择判定，POST `/api/v1/vision-tasks/{task_id}/decision`，例如 `{"capture_seq":1,"action":"pass"}`。直接判定可省略成功 ACK。具体动作含义见 [视觉任务说明](README.md#视觉任务机器人拍照闭环)。
4. 如响应丢失，在任务仍保留时重发同一抓拍、同一内容的请求可取得首次结果。判定动作、参数或原因冲突会被拒绝。收照与判定共用同一截止时间（默认 60 秒）。重试和 ACK 不会延长时间。新抓拍会有新编号，过期通知不得触发动作。

任务查询、SSE 和长轮询入口保持可用。重启时，内存任务、相机抓拍及判定记录不会恢复。已登记且未终结的回调任务转为 `task.unknown`，旧待发通知过期。已终结任务尚未发出的通知仍可按原策略投递。恢复通知需要相同数据库及允许列表，服务不会据此重放设备动作。数据库和审计记录不自动清理，请安排容量监测与备份。

## 4. E350 电批

### 工作台设置与控制

在 `--managed-api` 模式打开 [E350 电批](http://127.0.0.1:8082/tasks#e350)。原入口 `/e350/` 和 `/e350/manual/live` 也会跳到工作台。MDDriver 仅作为 Modbus TCP 客户端。需要 TCP/RTU 转换时，请在外部独立部署、配置和维护转换器，核对从站映射及写指令重发策略。不要让其他客户端同时控制电批。

1. 展开「连接设置与控制权限」，输入 IPv4 地址、TCP 端口及 1–127 的从站号。首次使用时默认只读。点击「验证并保存」通过 FC03 读取完成计数和最新结果。失败保留原连接，成功后保存到 `e350.local.toml` 或指定的配置文件。未配置时不会探测设备、启动采集线程或创建日志库。
2. 工作台显示最近一次完成扭矩、角度、耗时、结果和当前转速、故障代码。后台独立采集，关闭页面后仍会记录。「模拟调试」页面 `/e350/manual` 只在浏览器内模拟，模拟数据不会进入拧紧历史。
3. 真机控制仅支持基础款任务 0。默认本机操作员可勾选「允许当前设备的真机控制」，填写核对过的扭矩上下限和最高转速，再确认保存。切换地址、端口或站号时先取消授权并保存，采集列表重置为新站号。再为新设备核对限值。也可在启动前按 [配置示例](e350.example.toml) 指定唯一操作电脑 `operator_ip` 和限值。远程操作电脑不能通过网页授予权限。
4. 暂停队列调度，确认无运行任务和设备运动。点击「读取驱动器」，检查任务 0 参数。I/O 模式下可单独确认切换到通信控制，切换后需重新读取。读取成功后 60 秒内可输入目标扭矩和拧紧速度，或核对驱动器内已有的拧松配方。点击对应动作并确认。动作执行期间保持页面在前台。「停止电批」会请求清除启动位并核对转速。
5. 若通信中断或停止未确认，请立即现场检查，按现场规程使用独立急停。软件停止及心跳均无法保证断网时设备停机。未确认停止时禁止换站、新动作及恢复调度。

### HTTP 接口

路径前缀为 `/e350/api`。POST 及读取 metrics 需带 `X-E350-Action: 1`。POST 使用 JSON，最大 4096 字节。浏览器操作使用同源页面。配置、采集站号和手动动作限指定操作电脑，默认 `127.0.0.1`。请使用受控网络，避免以本机身份代理外部请求。

| 方法和相对路径 | 内容 |
|---|---|
| GET `/status` | `configured`、连接参数 `config`、配置版本 `revision`、权限 `can_configure`、`can_authorize`、`live`、限值 `limits`、队列是否暂停且空闲 `idle`、控制状态 `control` 和采集状态 `recording` |
| POST `/connection` | 传入最新配置版本 `revision`、`host`、整数 `port` 和 `unit`。试读成功后保存并返回新状态。版本过期返回 409。省略 `control` 时仅同一设备保留原授权 |
| GET `/metrics` | 默认读取工作台当前站，支持 `?unit=1`。检查 `errors`，`task` 表示最近一次完成结果 |
| GET `/manual/state`、POST `/manual` | 已授权的操作电脑读取驱动器控制状态并提交任务 0 动作 |
| GET `/history`、`/history.csv` | 毫秒时间戳 `start` 含、`end` 不含，`unit` 为 0 表示所有站，`page` 从 1 开始，每页 12 条。翻页和导出携带首次查询的 `until`。CSV 导出所有命中项，`tz` 为 UTC 偏移分钟，北京时间填 480 |
| POST `/recording` | 站号数组，例如 `[1,2]`。必须保留当前工作台电批的站号 |

仅本机操作员可以在 `/connection` 请求内提交 `control` 对象。`{"manual":false}` 撤销授权。授权时需提交 `manual: true`、`confirmed: true`、以 N·m 为单位的十进制字符串 `torque_min_nm` 和 `torque_max_nm`（最多三位小数）以及整数 `max_rpm`。返回值 `limits.minimum` 和 `limits.maximum` 的单位为 0.001 N·m。

动作请求与配置使用不同的版本号。调用 `/manual` 时遵循以下顺序。

1. 从 `/manual/state` 取 `revision`，提交 `action` 为 `inspect` 及该版本号。等到 `busy=false`、`ready=true` 且 `uncertain=false`，再取新版本号。
2. 每次仅提交一个 `switch`、`tighten` 或 `loosen` 和当前控制版本号。只有 `tighten` 还需要整数 `torque`（0.001 N·m）与 `speed`（rpm）。HTTP 成功只表示请求被接受。不要自动重试设备动作。
3. 持有该动作响应的客户端使用响应中的新版本号发送 `action` 为 `pulse` 的心跳，建议每 300 ms 一次。首次心跳到达后才允许写参数或启动。心跳有效期为 2 秒。跟踪 `busy`、`status`、`note`、`uncertain` 和 `result`，结束后重新读取。停止指令单独发送 `{"action":"stop"}`。心跳和停止都无需保持长连接。

### 记录与清理

在工作台打开「拧紧历史」或访问 `/e350/history`。首次读取每个设备和站号的累计完成数时建立基线。后续计数增加后读取六个结果寄存器，复读计数一致才写入。相同扭矩的两次拧紧仍是两条记录。计数跳跃只记录可确认的最新结果，`gap` 和汇总 `missed` 表示缺失次数。时间为采集端检测时间。默认库为 `e350.sqlite3`。若需沿用原历史，可在原服务停止后备份并指定兼容的原历史库路径，确保只由一个采集进程写入。

管理员清理功能默认关闭。在受控的服务环境中配置由 `admin_key_env` 指定的独立随机管理员凭据（至少 32 个可打印 ASCII 字符），不要写入 TOML 或 URL。仅从工控机本机 127.0.0.1 访问历史页可使用该入口。不要使用面向局域网的反向代理转发此管理接口。

1. 在「拧紧历史」选择时间和站号并查询。未限定时间和站号时，命中范围为全部历史。先核对总条数，按需导出 CSV。
2. 选择「删除查询结果」，核对弹窗的实际范围，输入管理员凭据和命中条数，确认永久删除。作用范围包含所有分页。操作不可撤销。
3. 服务只清理该次查询快照内的记录。新写入记录、采集进度、采集站号及删除审计保留。

接口为 POST `/e350/api/history/delete`。受控管理员客户端须通过 Authorization 的 Bearer 方式认证。正文必须包含 `start`、`end`、`unit`、`until`、`expected`（查询返回的 total）和 `confirm`（固定为 `DELETE`）。全部时间范围为 0 至 253402300799999。更改范围后重新查询。权限不足返回 403，快照与条数不符时事务回滚。审计表 `deletion_audit` 记录删除时间、操作者、站号、时间范围、快照上限和删除数量。
