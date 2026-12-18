# wecom-bridge

企微「本人身份」通道的**客户端桥（sidecar）**：独立进程、独立可运行包，实现
`docs/wecom-p0-taskboard.md` 第 1 节冻结的 **契约 v1（10 个接口）**，供 Relay 的
`WeComPersonalMirror` 与 `WeComAdapter` 调用。

- 没有真实企微客户端也能完整联调：内置 `mock` driver（不只是静态桩，数据落 SQLite，
  发送后可读回、重启后 `msg_id` 不变）。
- 换真实客户端实现只改 **一个环境变量**（`BRIDGE_DRIVER`），路由与契约层一行不动。
- 只依赖仓库 `.venv` 已装的 `fastapi / uvicorn / httpx / pydantic / pytest`；
  持久化用标准库 `sqlite3`，**未新增任何 pip 包**。

---

## 1. 30 秒启动（mock driver）

在仓库根目录 `D:\relay-workspace`：

```powershell
$env:BRIDGE_TOKEN = "dev-token"      # 必填：与 Relay 的 WECOM_PERSONAL_TOKEN 一致
$env:BRIDGE_DRIVER = "mock"
.venv\Scripts\python.exe -m uvicorn bridge.app.main:app --port 8790
```

```bash
# bash / Linux 通道机
BRIDGE_TOKEN=dev-token BRIDGE_DRIVER=mock \
  .venv/Scripts/python.exe -m uvicorn bridge.app.main:app --port 8790
```

冒烟（另开一个终端）：

```powershell
$h = @{ "X-Relay-Token" = "dev-token" }
Invoke-RestMethod http://127.0.0.1:8790/v1/health -Headers $h
Invoke-RestMethod "http://127.0.0.1:8790/v1/messages?chat_id=zhangsan&limit=50" -Headers $h
```

```bash
curl -s -H 'X-Relay-Token: dev-token' http://127.0.0.1:8790/v1/health
curl -s -H 'X-Relay-Token: dev-token' 'http://127.0.0.1:8790/v1/messages?chat_id=zhangsan&limit=50'
```

要点：

- **`BRIDGE_TOKEN` 为空时进程立即失败退出**（uvicorn 加载 app 即抛
  `ConfigError`，exit code 非 0）。不存在“空密钥空跑”的降级模式。
- 首次启动会写入演示数据：会话 `zhangsan`（张三）、`group_demo`（项目群），
  3 条消息（含一条带 `报表.png` 图片资源的消息）、3 个联系人、群成员。
- 数据默认落在 `bridge/data/registry.sqlite3`（已被 `.gitignore` 的 `*.sqlite3`
  覆盖）。**删掉该文件即可重置演示数据**。
- **只支持单实例单 worker**：SQLite 注册表不允许两个 bridge 进程共享同一个
  `BRIDGE_DB_PATH`；需要横向扩展时每个实例配独立数据库。
- `/docs`、`/redoc`、`/openapi.json` 均已关闭（对外只有 10 个 `/v1` 接口）。
- 停止用 `Ctrl+C`。

也可以用便捷入口（读取 `BRIDGE_HOST` / `BRIDGE_PORT`）：

```powershell
.venv\Scripts\python.exe -m bridge
```

---

## 2. 环境变量清单

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `BRIDGE_TOKEN` | **是** | 无 | 共享密钥。请求头 `X-Relay-Token` 必须与之匹配。仅全空白视为空 → 启动失败；**首尾空白不会被 strip**，请勿带首尾空白（否则需让 Relay 发同样的字节）。 |
| `BRIDGE_DRIVER` | 否 | `mock` | driver 名。已注册：`mock`、`windows-ocr`（§10）。未知名字启动即失败并列出可用名。 |
| `BRIDGE_DB_PATH` | 否 | `bridge/data/registry.sqlite3` | SQLite 文件：`msg_id` 注册表、发送回执、mock 数据。仅支持单实例单 worker。 |
| `BRIDGE_MAX_FILE_BYTES` | 否 | `20971520`（20 MiB） | `POST /v1/send-file` 单文件上限，超出返回 `413 file_too_large`。两道闸：`Content-Length` 大于上限 + 64 KiB 的请求在进路由前直接 413（快速失败）；**被路由实际读取**的请求体在中间件里逐字节流式累计（chunked、无 CL、CL 谎报都算），超限立即中断并返回 413，不预先整包 buffer。路由完全不读 body 的请求（如 GET）不走此闸——未读 body 由 ASGI server 高水位限流（G2，见 §5）。 |
| `BRIDGE_MAX_DOWNLOAD_BYTES` | 否 | `20971520`（20 MiB） | 资源下载上限；`GET /v1/messages/.../resources/...` 超过返回 `413 file_too_large`。driver 返回流式资源（`DriverResourceStream`）时**边读边累计**，超限立即中断并关闭流，不会把超大资源整块读进内存再判断。 |
| `BRIDGE_READ_TIMEOUT` | 否 | `10`（秒） | 读类 driver 调用超时；超时映射 `503 client_not_running`（retryable）。流式资源下载的整条流总时长上限 = 本值 × 3（§5）。 |
| `BRIDGE_WRITE_TIMEOUT` | 否 | `30`（秒） | 写类 driver 调用超时；超时映射 `502 send_failed`（不重试）。 |
| `BRIDGE_RETENTION_DAYS` | 否 | `0`（不清理） | `msg_ids` 保留天数。建议 ≥ 2（Relay 回溯 24h + overlap），推荐 30；发送回执固定保留 7 天。开启清理会破坏老消息 id 稳定性（见 §4.1）。 |
| `BRIDGE_VERSION` | 否 | `1.0.0` | `/v1/health.version` 的默认值（driver 也可自带）。 |
| `BRIDGE_MOCK_LOGGED_IN` | 否 | `true` | 仅 mock driver：`false` 模拟未登录（`/v1/health` → `ok=false`，其余接口 401 `logged_out`）。 |
| `BRIDGE_OCR_ALLOW_WRITE` | 否 | `false` | 仅 `windows-ocr` driver：是否开启受控写路径。**默认关闭**，未开启时 `send_text` / `send_file` 返回 `400 capability_unsupported` 且不产生任何抓屏/鼠标/键盘动作。只有显式设为 `1`（或 `true`）才启用，启用有向错会话发消息的风险（§10）。 |
| `BRIDGE_OCR_SELF_USERID` | 否 | `ocr-self` | 仅 `windows-ocr`：OCR 读不到真实本人 userid，用它填充 `self.userid` 与本人消息的 `sender_id`（占位值，Relay 不应把它当真实企微 userid）。 |
| `BRIDGE_OCR_SELF_NAME` | 否 | `OCR 操作者` | 仅 `windows-ocr`：本人消息的 `sender_name` 占位名。 |
| `BRIDGE_HOST` | 否 | `127.0.0.1` | 仅 `python -m bridge` 使用。 |
| `BRIDGE_PORT` | 否 | `8790` | 仅 `python -m bridge` 使用。 |

`BRIDGE_TOKEN` 的比对使用 `hmac.compare_digest`（常量时间），缺失与错误都返回
`401 unauthorized`。鉴权在 ASGI 中间件里先于请求体解析执行：**带错误 token 的畸形
JSON 得到 401 而不是 400**。

---

## 3. 接口

所有接口前缀 `/v1`，所有请求带 `X-Relay-Token`。响应字段**严格**取自任务书第 1.2 节，
由 Pydantic 模型 `extra="forbid"` 保证“该有的不缺、不额外发明字段”。

| # | 方法 路径 | 成功响应（顶层字段） |
|---|---|---|
| 1 | `GET /v1/health` | `ok, state, logged_in, version, last_event_at, queue_depth` |
| 2 | `GET /v1/self` | `userid, name, avatar_url, corp_id, corp_name` |
| 3 | `GET /v1/capabilities` | `profile, stable_ids, per_message_ts, history_backfill, file_original, send_receipt, quote_reply, mentions, contacts, group_members` |
| 4 | `GET /v1/conversations?since=&limit=` | `items[{chat_id, chat_type, title, last_msg_at, unread}], next_cursor` |
| 5 | `GET /v1/messages?chat_id=&since=&limit=&cursor=` | `items[Message], next_cursor` |
| 6 | `GET /v1/messages/{msg_id}/resources/{resource_id}` | 二进制 + `Content-Type` / `Content-Disposition` |
| 7 | `POST /v1/send` | `msg_id, ts, quote_applied` |
| 8 | `POST /v1/send-file`（multipart） | `msg_id, ts, caption_msg_id`（无文案时为 `null`） |
| 9 | `GET /v1/contacts?q=&limit=` | `items[{userid, name, kind, avatar_url}]` |
| 10 | `GET /v1/conversations/{chat_id}/members` | `items[{userid, name}]` |

`Message`：`msg_id, chat_id, chat_type, sender_id, sender_name, is_self, type, text,
ts, ts_precision, resources, raw`；`resources[]`：`resource_id, kind, filename, size, mime`。

约定：

- 时间统一 RFC3339 + 显式时区偏移（`2026-11-30T13:00:00.123+00:00`）。请求里的
  `since` 必须带偏移，否则 `400 bad_request`。
- `limit`：messages / conversations 上限 50，contacts 上限 200；超过上限**收敛**为上限，
  非正数或非数字返回 `400 bad_request`。
- multipart 里 `chat_id`、`file` 必填；`chat_type`、`text`、`client_msg_id` 可选
  （Relay 现在只发 `chat_id` / `text` / `file`）。
- `POST /v1/send` 的 `mentions` 接受 `[{userid, name}]`；`chat_id` 与每个
  `mentions[].userid` 都走与资源路径相同的标识符校验，命中 `400 bad_request`；
  响应不新增字段。**统一字符集（唯一真相：`bridge/app/identifiers.py`）**：
  `[A-Za-z0-9_.:@$-]`，长度 ≤180；仍然拒绝 `/`、`\`、`..`、NUL、空白、控制字符与
  其它字符。`@`/`$` 是路径段合法字符，真实企微群 id（如 `12345678@chatroom`）可用；
  同一套常量被出站 driver 校验、入站 `validate_path_component`、探针脚本共同引用，
  不再出现“入站接受、出站拒绝”。
- `reply_to_msg_id`：**格式非法**（不是 `sc:` + `[A-Za-z0-9_.:@$-]{1,176}`）→
  `400 bad_request`（调用方 bug）；**格式合法但本 bridge 未分配/已被保留期清掉** →
  正常发送 + `quote_applied=false`（契约 1.2 的显式降级，开保留期/换 DB 后不会让
  引用回复全灭）。目标存在但该 driver 没有原生 id 时同样是 `quote_applied=false`。
- **超长/非法 id 策略（写进契约）**：请求入参里的 `chat_id` / `userid` / `msg_id` /
  `resource_id` 超过契约上限或字符集非法直接 `400 bad_request`；driver 返回的
  消息/会话/资源 id 若超长或字符集非法，**只跳过该条**（消息整条跳过，资源只跳过该
  资源）并记录 warning，绝不截断，也**不会**让一整页 50 条因 1 条坏 id 而失败；被跳过
  的 id 不会注册，因此不会留下永远 404 的下载 URL（R1/F4）。
- **driver 输出字符集（R1/F4，接真实 driver 前必须知道）**：driver 返回的 `chat_id`
  与 `resource_id` 必须匹配共享白名单 `[A-Za-z0-9_.:@$-]+`，且不允许 `..`、不允许为空、
  长度分别 ≤180。含 `/`、`\`、`..`、NUL、空白或其它字符时该条被跳过 + warning
  （R1 的历史行为是整页 500，F4 收敛为单条失败范围）。
- **鉴权与请求体**：`/v1` 中间件在路由之前校验 `X-Relay-Token`；随后预检
  `Content-Length`，大于 `BRIDGE_MAX_FILE_BYTES + 64 KiB`（multipart 余量）直接
  `413 file_too_large`，不会读取请求体。内层中间件包装 `receive`，对**被路由实际
  读取**的 body 逐字节累计：chunked、无 CL、CL 谎报都会在超限的那一块立即中断并
  返回 413，且不做整包预缓存。路由不读 body 的请求（如 GET）不会在这里被计数/413，
  未读 body 由 ASGI server 高水位限流（G2）。带错误 token 的请求仍是 401（鉴权在外层，
  先于任何 body 读取）。
- 路由内仍保留 token 依赖作为第二道防线。
- 鉴权失败恒为 `401 unauthorized`；`/docs`、`/redoc`、`/openapi.json` 不存在（404）。

### 3.1 错误码

错误体统一为：

```json
{"error": {"code": "logged_out", "message": "企微客户端未登录（需要在通道机上扫码）", "retryable": false}}
```

契约表（任务书 1.3）：

| code | HTTP | retryable | Relay 行为 |
|---|---|---|---|
| `logged_out` | 401 | false | `login_required`，不重启，等人工扫码 |
| `client_not_running` | 503 | true | `reconnecting`，退避 |
| `ui_not_found` | 500 | true | 计入失败率 |
| `send_failed` | 502 | false | `delivery_status=failed` |
| `capability_unsupported` | 400 | false | 转 `CapabilityError` |
| `rate_limited` | 429 | true | 尊重 `Retry-After`（本实现会带该响应头） |

传输层扩展（契约表未列出，但错误体形状不变；已在 README 与代码里固定，便于 Relay 识别）：

| code | HTTP | retryable | 场景 |
|---|---|---|---|
| `unauthorized` | 401 | false | `X-Relay-Token` 缺失/不匹配（中间件先于请求体解析） |
| `bad_request` | 400 | false | 参数校验失败、`since` 无时区、`cursor` 非法、标识符字符集非法/超长、`reply_to_msg_id` **格式**非法 |
| `bad_request` | **409** | false | 同一 `client_msg_id` 先用于 `/v1/send` 又用于 `/v1/send-file`（或反之）；不会静默发第二条 |
| `not_found` | 404 | false | 未知路由（含已关闭的 `/docs`） |
| `resource_missing` | 404 | false | 消息或资源不存在；未在注册表分配过的 `msg_id` 直接 404，**不会**回退去问 driver |
| `file_too_large` | 413 | false | 上传超过 `BRIDGE_MAX_FILE_BYTES`（`Content-Length` 预检快速失败 + 被路由实际读取的 body 逐字节流式累计，含 chunked/CL 谎报；路由不读 body 的请求由 ASGI server 高水位限流，G2）；下载超过 `BRIDGE_MAX_DOWNLOAD_BYTES`（流式累计，超限立即中断） |
| `internal_error` | 500 | true | driver 未预期异常、发送回执损坏、driver 资源流连续返回空 chunk（**不泄漏 traceback / 异常文本**） |

Driver 异常映射规则（`bridge/app/service.py::call_driver`，读/写两套语义）：

| driver 抛出 | 读路径 | 写路径（`send_text` / `send_file`） |
|---|---|---|
| `BridgeError`（driver 主动抛） | 原样透传 | `rate_limited`(429) 原样透传（含 `Retry-After`）；其它 retryable（`ui_not_found`/`client_not_running`/…）→ `502 send_failed` + unknown 回执 + “先核对”（G1）；非 retryable 原样透传 |
| `TimeoutError` / `asyncio.TimeoutError` | `503 client_not_running` | `502 send_failed` |
| `ConnectionError` / `OSError` | `503 client_not_running` | `502 send_failed` |
| `NotImplementedError` | `400 capability_unsupported` | `400 capability_unsupported` |
| 其它任何异常 | `500 internal_error` | `502 send_failed` |

写路径统一映射成 `send_failed`（retryable=false）的原因：写操作可能已经到达客户端，
自动重试会重复发送；Relay 应把该条标记为 `delivery_status=failed` 由用户决定。
写路径上只有 `429 rate_limited` 被视为「接收前拒绝」，允许同一 `client_msg_id` 重开；
其它 retryable 码按“结果未知”处理（G1）。所有映射都不把 driver 的异常文本或堆栈
回给 Relay，只写通道机日志。

**注册表 busy/locked（R2/F1）**：SQLite 的 busy 重试不再是最坏 `5 × 10s`，而且预算
只累计 **SQLite busy 等待**——driver health/发送/读取的耗时、以及“慢但空闲（无锁）”
的连接等待都**不**计入。一个 HTTP 请求内的所有注册表操作共享
`registry.REGISTRY_REQUEST_BUDGET_SECONDS`（3 秒）的 busy 等待额度；单次连接最多等
0.5s。额度耗尽或重试次数用尽时按请求方向映射：读请求 → `503 client_not_running`
（retryable），写请求 → `502 send_failed`（不自动重试）。错误文案区分两种原因：
“busy 等待累计超过预算” vs “SQLite locked/busy 重试 N 次仍未成功”；慢 driver
（3 秒以上）的 `/v1/send` 与 `GET /v1/messages` 仍返回 200，慢但无锁的 50 条分页
也不会 503。

---

## 4. 身份与一致性

### 4.1 `msg_id`（最重要的一条）

- 全局稳定、≤180 字符、**必带 `sc:` 前缀**（与 aibot 裸 `msgid` 隔离）。前缀只加一次。
- `bridge` profile：driver 返回客户端数据层真实 id，`msg_id = "sc:" + native_id`。
- 没有真实 id 的 driver（`uia` 风格）：driver 必须给出跨轮询稳定的 `logical_key`
  （或 `native_id`）；`bridge/app/registry.py` 用 SQLite 首次分配、之后命中，
  **进程重启后同一逻辑消息仍是同一个 `msg_id`**。
- `msg_id` 是 Relay 的幂等键（`Message.platform_msg_id` 唯一约束），所以它必须在
  sidecar 侧权威、跨轮询稳定。
- 原生 id 只有匹配白名单（`[A-Za-z0-9_.:-]{1,176}`）才会被直接嵌入 `msg_id`；
  含 `/`、`\`、空白、换行、NUL 或超长的 native id 一律退化为
  `sc:` + sha1(key) 的确定性摘要，既保证 `msg_id` 合法可寻址，也避免把路径片段
  带进 URL。
- **driver 输出的 `chat_id` / `resource_id` 规则（R1/F4）**：必须匹配共享白名单
  `[A-Za-z0-9_.:@$-]+`（唯一真相是 `bridge/app/identifiers.py`，与入站校验、探针
  同一常量），不允许 `..`、不允许为空、长度分别 ≤180。违反时**只跳过该条**（消息
  整条跳过，资源只跳过该资源）并记录 warning，不截断、不再让整页 500；被跳过的 id
  不注册，因此不会留下下载永远 404 的注册记录。原因：`native_id` 可以做摘要兜底，
  而 `resource_id` 是 Relay 真正拼进下载 URL 的路径片段。`@`/`$` 是合法路径字符，
  真实群 id `12345678@chatroom` 因此可以通过出站、入站与下载三条路径。
- **保留窗口**：注册表默认永久保留。设置 `BRIDGE_RETENTION_DAYS=30` 会在启动时删除
  30 天前的 `msg_ids`（发送回执固定保留 7 天）。删除映射会破坏老消息 id 的稳定性：
  下次再看到同一逻辑消息会分配新 id，Relay 可能重复入库。因此只有在「Relay 回溯
  窗口 + overlap 远小于保留期」时才应开启。

### 4.2 发送回执与幂等

- `POST /v1/send` / `/v1/send-file` 返回的 `msg_id` 与随后 `GET /v1/messages` 中
  同一条消息的 `msg_id` **完全一致**（mock driver 会写入同一条 echo 消息，测试覆盖）。
- **driver 契约（无 native_id 时）**：`DriverSendResult.logical_key` /
  `DriverSendFileResult.logical_key` 必须返回与该消息之后从 `list_messages` 得到
  的 `DriverMessage.logical_key` **完全相同**的值；service 在 `native_id` 为空时用它
  调用注册表分配 `msg_id`。只要 driver 遵守这一点，`uia` 风格 driver 也能满足硬性
  回执一致性。
- **非 conforming driver 不再有兜底 key（R3）**：`native_id` 与 `logical_key` 都给不出
  时，service **不会**再用内部 `send:/file:` 兜底 key（那会让发送响应与之后轮询的
  `msg_id` 静默不一致，破坏 Relay 的 `sent:<msg_id>` 精确去重）。但此时 driver 已被
  调用、消息可能已经送达，所以不存在“干净的 400 拒绝”：响应是
  `502 send_failed`（retryable=false），message 以固定前缀
  `[driver_contract_violation] ` 开头，并写明“消息可能已送达，请先到客户端核对后再
  决定是否重发”；回执落 `unknown`，同一 `client_msg_id` 重试只会重放该提示，不会
  再次调用 driver。
  注意 `/v1/capabilities.send_receipt` 的语义是**给 Relay 的降级开关**：`false` 表示
  “不要相信发送回执的身份绑定，请用内容窗口去重兜底”，它**不**授权 bridge 生成兜底
  key，也不解除上面的发送身份要求。
- **回执状态机（R7/F2/F3）**：带 `client_msg_id` 的发送按以下状态落盘
  （主键 `(driver, client_msg_id, kind)`）：
  1. **发送前**先写 `pending`（`begin_receipt` 返回“是否真的插入/是否可重开”）；
     另一个 worker 已占用该 key 时直接按已存在回执处理，**不调用 driver**（F8）。
  2. **只有 driver 调用本身抛错**才落「明确失败」类状态。**只有 `429 rate_limited`
     允许重开**：它是唯一无歧义的「平台在接收前拒绝」，落 **`retryable`**，下一次同
     `client_msg_id` 会把该行重开为 `pending` 并**真正重试 driver**（F3/G1，避免 429
     被永久缓存成 livelock）。`ui_not_found` / `client_not_running` 等其它 retryable
     码可能发生在「点击/投递之后」，写路径一律落 **`unknown`** 并回 502 非重试 +
     “先到客户端核对”（与 F2 一致）——driver 契约要求：发送路径抛 retryable 错误必须
     保证消息未送达，否则视为违约（见 `drivers/base.py` Identity contract 与 §6）。
     非 retryable 的 driver 错误落 `failed`。
  3. driver 返回之后才发生的失败（身份校验、`msg_id` 分配、caption 绑定等）一律落
     **`unknown`**（可附已算出的 `msg_id` 便于对账），响应
     `502 send_failed` + “消息可能已送达，请先到客户端核对后再决定是否重发”（F2）。
  4. 成功落 `sent`，payload 保存首次响应；**mark_sent 失败时行停在 `pending`**，
     日志会记下已算出的 `msg_id` 便于对账，响应同样是 502 + “先核对”，不会写
     `failed`。
  重放规则：`sent` 逐字节回放；`pending` / `unknown` / `failed` 一律 non-retryable
  且**不引导自动重发**（pending/unknown 只提示先核对；failed 明确该 key 已终结）。
  带 `retryable=true` 的旧 `failed` 行在回放时降级为 502 非重试 + “该 client_msg_id
  已终结，请用新 id（重发前先到客户端核对）”，不会让调用方按 `Retry-After` 空转。
  注意本实现**不会**在 pending/failed 文案里建议调用方换 key 重发。
- 重复提交**逐字节返回首次响应**（含 `ts`、`quote_applied`、`caption_msg_id`）。
  同一个 `client_msg_id` 跨 `/v1/send` 与 `/v1/send-file` 复用会返回
  `409 bad_request`，不会静默 miss。
- Relay 当前只在 `/v1/send` 传 `client_msg_id`；`/v1/send-file` 的幂等仅在调用方提供时生效。
- `reply_to_msg_id`（R4/F6）：**格式非法** → `400 bad_request`；**格式合法但本 bridge
  未分配/已过期** → 正常发送 + `quote_applied=false`。目标存在但 driver 没有原生 id
  可引用时也是 `false`。开 `BRIDGE_RETENTION_DAYS` 或换 `BRIDGE_DB_PATH` 后老引用
  不会让回复失败。
- **caption 绑定（F11）**：`/v1/send-file` 的 `caption_msg_id` 只来自
  `DriverSendFileResult.caption_native_id`；driver 没给就是 `null`，bridge 不再生成
  `caption:{msg_id}` 兜底 key。`null` 表示“caption 未绑定，Relay 不要用它去重”，
  send-file 的幂等仍以 `client_msg_id` 回执为准。

### 4.3 登录态

- 未登录时：`/v1/health` 仍返回 200（`ok=false, logged_in=false, state=login_required`），
  其余接口（`/v1/self`、全部读接口与写接口）返回 `401 logged_out, retryable=false`。
- `/v1/capabilities` 描述 driver 静态能力，未登录也返回 200。

---

## 5. 资源下载与安全

`GET /v1/messages/{msg_id}/resources/{resource_id}`：

- 返回原始字节；`Content-Type` 来自 driver（非法 MIME 自动降级为
  `application/octet-stream`）。
- `Content-Disposition: attachment; filename="<ASCII fallback>"; filename*=UTF-8''<pct-encoded>`
  —— 中文名按 **RFC5987** 百分号编码，并额外提供 ASCII 兜底名；CR/LF、引号、
  路径分隔符不会进入响应头。
- 拒绝路径穿越：`msg_id` / `resource_id` 中不允许 `/`、`\`、`..`、NUL、控制字符，
  命中返回 `400 bad_request`；路由层对编码斜杠（`..%2F..%2F`）直接 404，
  两种情况都不会读到任何文件。
- 资源不存在返回 `404 resource_missing`；**未在注册表分配过的 `msg_id` 直接 404，
  不会回退去问 driver**（防止按猜测的 id 枚举客户端数据）。
- 上传大小上限 `BRIDGE_MAX_FILE_BYTES`（默认 20 MiB），超出返回 `413 file_too_large`；
  两道闸都算：带 `Content-Length` 的请求在路由前预检（快速失败），**被路由实际读取**
  的 body 在中间件里逐字节**流式累计**（chunked、无 CL、CL 谎报都在内），越界的那一块
  到达时立即中断（其余 body 不再读取），且不做整包预缓存。路由完全不读 body 的请求
  （如 GET）不会在这里被计数/413，未读 body 由 ASGI server 高水位限流（G2）。
- 下载大小上限 `BRIDGE_MAX_DOWNLOAD_BYTES`（默认 20 MiB），超出同样返回
  `413 file_too_large`。driver 返回 `DriverResourceStream` 时 bridge **边接收边累计**，
  超过上限立即中断并关闭流，不会先把超大资源整块读进内存；整块 `DriverResourceBytes`
  形式仍被接受（小资源适用），但同样受上限约束（且此时 driver 已付出内存代价）。
  流式 drain 还有两个保护（F7）：连续 8 个空 chunk 视为无进展 → `500 internal_error`；
  整条流的总时长上限 = `BRIDGE_READ_TIMEOUT × 3`（默认 30s），超时映射
  `503 client_not_running`（避免“慢而不断”的流长期占用请求与内存）。

---

## 6. 新增真实 driver

1. 在 `bridge/app/drivers/` 新建模块，实现 `bridge/app/drivers/base.py` 里的
   `Driver` 协议（全是 `async` 方法）：

   ```python
   from ..drivers.base import (
       DriverCapabilities, DriverConversation, DriverHealth, DriverMessage,
       DriverMessagePage, DriverResourceBytes, DriverResourceStream,
       DriverSelf, DriverSendResult, DriverSendFileResult, DriverContact,
       DriverMember,
   )

   class MyDriver:
       name = "my-client"

       async def close(self) -> None: ...
       async def health(self) -> DriverHealth: ...
       async def self_info(self) -> DriverSelf: ...
       async def capabilities(self) -> DriverCapabilities: ...
       async def list_conversations(self, *, since, limit): ...
       async def list_messages(self, *, chat_id, since, limit, cursor): ...
       # 二选一：小资源返回 DriverResourceBytes(data=..., filename=..., mime=...)，
       # 可能接近下载上限的大资源返回 DriverResourceStream(chunks=<async gen>, ...)。
       async def read_resource(self, *, native_msg_id, resource_id): ...
       async def send_text(self, *, chat_id, chat_type, text,
                           reply_to_native_id, mentions, client_msg_id): ...
       async def send_file(self, *, chat_id, chat_type, data, filename,
                           mime, text, client_msg_id): ...
       async def list_contacts(self, *, query, limit): ...
       async def list_members(self, *, chat_id): ...
   ```

2. 在 `bridge/app/drivers/__init__.py` 的 `DRIVER_FACTORIES` 注册：

   ```python
   from .my_client import MyDriver
   DRIVER_FACTORIES["my-client"] = lambda settings: MyDriver(...)
   # 或运行时调用 register_driver("my-client", factory)
   ```

3. 启动时只改环境变量：

   ```powershell
   $env:BRIDGE_DRIVER = "my-client"
   .venv\Scripts\python.exe -m uvicorn bridge.app.main:app --port 8790
   ```

4. `capabilities` 必须如实声明（`stable_ids` / `per_message_ts` / `history_backfill` /
   `file_original` / `send_receipt` / `quote_reply` / `mentions` / `contacts` /
   `group_members`）。Relay 会据此降级，声明错了比不支持更糟。

仓库内置的第二个真实驱动是 `windows-ocr`（屏幕 OCR，读写都受限）；它已经注册在
`DRIVER_FACTORIES` 里，把 `BRIDGE_DRIVER` 设为 `windows-ocr` 即可选择，详见 §10。
它故意声明 `stable_ids=false` / `per_message_ts=false` / `send_receipt=false`，因此可
用来验证 Relay 的降级路径，而不是当生产级入站方案。

driver 必须遵守的六条硬约束：

- **身份**：能给出客户端真实 `native_id` 就填 `native_id`；给不出就填跨轮询稳定的
  `logical_key`，否则 `DriverMessage` 构造会直接报错（`msg_id` 无法稳定）。
- **发送身份**：`send_text` / `send_file` 返回的 `native_id` 必须与之后读取该消息时
  driver 返回的 `native_id` 相同；没有 `native_id` 时，必须用
  `DriverSendResult.logical_key` / `DriverSendFileResult.logical_key` 返回与
  `DriverMessage.logical_key` 相同的值（service 据此分配同一个 `msg_id`）。
  两者都不给时 bridge 不会生成兜底 key：消息已被 driver 接收，响应是
  `502 send_failed` + `[driver_contract_violation] ` 前缀 + “先到客户端核对”，
  回执落 `unknown`，同 key 重试不再调用 driver。
- **retryable 承诺**：`send_text` / `send_file` 抛 **retryable** 错误（`retryable=true`，
  如 `client_not_running` / `ui_not_found`）**必须**保证消息未送达；如果可能已经送达，
  必须改抛非 retryable 的 `send_failed`，否则视为违约——bridge 会把该次发送记为
  `unknown` 并拒绝同 key 自动重发；唯一允许重开同 key 的 retryable 码是
  `429 rate_limited`（平台在接收前拒绝）。
- **标识符字符集（R1/F4）**：`list_messages` / `list_conversations` 返回的 `chat_id`、
  `list_messages` 返回的 `resources[].resource_id` 必须匹配共享白名单
  `[A-Za-z0-9_.:@$-]+`（`@`/`$` 合法），不得含 `/`、`\`、`..`、NUL、空白或其它字符，
  长度分别 ≤180。违反时 bridge **只跳过该条**并 warning，不会注册不可寻址的 id，
  也不会让整页失败。
- **资源读取**：可能接近下载上限的资源请返回 `DriverResourceStream`（流式），
  bridge 会边读边计数并在超限时立即中断；返回整块 `DriverResourceBytes` 也可用，
  但超限只能在整块拿到之后才发现。流式实现不要持续 `yield b""`（连续空 chunk 会被
  判为无进展），整条流也要在 `READ_TIMEOUT × 3` 内结束。
- **caption**：`send_file` 带文案时若想让 Relay 精确绑定 caption，请返回
  `caption_native_id`；不返回也可以，但响应的 `caption_msg_id=null` 表示
  “caption 未绑定，Relay 不要用它去重”，bridge 不会伪造 `caption:<msg_id>` 兜底 key。
- **能力声明**：如果 driver 目前只能读、不能为发送给出稳定身份，必须在
  `/v1/capabilities` 里声明 `send_receipt=False`，让 Relay 对其历史消息启用内容窗口
  去重兜底。注意该声明**不解除**发送身份约束：`/v1/send` 仍要求返回
  `native_id` 或 `logical_key`，否则按上面的发送身份违约处理。

---

## 7. 测试

```powershell
.venv\Scripts\python.exe -m compileall -q bridge
.venv\Scripts\python.exe -m pytest bridge/tests -q
```

`bridge/tests/` 覆盖（当前共 **282** 个用例；P3 加固前为 190）：

- 认证：10 个接口 × 缺失/错误 token → 401 `unauthorized`；断言确实调用
  `hmac.compare_digest`；`BRIDGE_TOKEN` 为空时 uvicorn 子进程启动失败；中间件先于
  请求体解析（畸形 JSON + 无 token → 401）、超大 `Content-Length` → 413。
- 10 个接口 happy path：逐字段校验字段集合与 JSON 类型（`bool`/`int` 严格区分）。
- `msg_id`：`sc:` 前缀、跨次读取稳定、**跨 app 重启稳定**、**跨真实 uvicorn 进程重启稳定**；
  只给 `logical_key` 的 driver 也验证注册表分配结果稳定。
- 发送：响应 `msg_id` 与读回一致（含只给 `logical_key` 的 driver）、`client_msg_id`
  幂等（不产生双气泡）、跨端点复用同 key → 409、`chat_id`/`mentions.userid` 的
  `/ \ .. NUL`/超长 → 400、写路径 `RuntimeError`/`OSError`/超时 → 502 `send_failed`、
  driver 主动抛 `BridgeError` 原样透传。
- 错误：driver 抛 `RuntimeError`/`ConnectionError`/`NotImplementedError`/`RateLimited`
  的映射，且响应无堆栈、无驱动异常文本；参数校验错误只回显 `loc`/`type`，不回显输入值。
- 登录态：`/v1/health` 的 `ok=false`，`/v1/self` 与写接口 `401 logged_out`。
- 资源：二进制与 `Content-Type`/`Content-Disposition`、RFC5987 中文名、路径穿越拒绝
  （反斜杠/编码斜杠/`msg_id` 三类）、文件名清洗、下载上限 413、未分配 `msg_id`
  的 404 不调用 driver。
- 注册表：native id 白名单与确定性摘要、恶意 native id 仍可下载、两个 `SqliteRegistry`
  多线程并发 `resolve` 1000 次无异常且 id 唯一、保留期清理、旧回执表自动迁移、
  locked/busy 在各路径映射为 `client_not_running`/`send_failed`。
- 分页：`next_cursor` 游标遍历、`limit` 收敛、`since` 过滤、contacts 搜索。
- 超长 id：请求侧 400、driver 返回的会话/消息/联系人/资源超长时跳过而非截断。
- 超时与并发：读/写超时分别映射 503/502 且及时返回；slow registry 下并发
  `GET /v1/messages` 时 `/v1/health` p95 < 100ms（验证 `asyncio.to_thread` 卸载）。
- driver 抽象：`Driver` 协议 isinstance、全部方法为 async、`BRIDGE_DRIVER` 选择、
  注册新 driver 后可切换。
- **P3 加固（`test_p3_hardening.py`，R1-R8 + 评审修复轮 F1-F11）**：
  - R1/F4：driver 输出带 `/`、`\`、`..`、NUL、空白的 `resource_id`/`chat_id`
    **只跳过该条**并 warning，页面仍 200、无不可寻址注册记录；`12345678@chatroom`
    与含 `$` 的 id 在出站、入站、下载三条路径上都能往返；正常 id 仍可下载；
  - R2/F1：busy 预算只累计 SQLite busy 等待——慢 driver（>3s）的 send/messages
    仍 200、慢但空闲的 50 条分页仍 200；持续 busy 下读 503/写 502 且有界；
    预算在同一请求的多次 registry 调用间共享；两种耗尽原因文案可区分；
  - R3/F2：非 conforming driver 发送后返回 502 `send_failed` + “消息可能已送达，
    请先到客户端核对” + `[driver_contract_violation]` 前缀，回执落 `unknown`
    （不落 `failed`）；同 key 重试不再调用 driver；文件发送同理；
  - R4/F6：`reply_to_msg_id` **格式非法** → 400 且不调用 driver、不写回执；
    格式合法但未分配/已过期 → 200 + `quote_applied=false`（引用回复不再全灭；
    driver 即使谎报 `true` 也会被强制为 `false`）；合法目标仍 `quote_applied=true`；
    只有 logical_key 的目标显式降级；
  - R5：旧回执表迁移中途中断 → 整体回滚（旧表完好、无半迁移结构），重启后重跑
    迁移且不丢回执；v2 回执表补 `status` 列后仍可读可写；
  - R6/F5：chunked（JSON/multipart）在流式读取中累计，超限即 413 并停止读取；
    限额内 chunked 照常成功；`Content-Length` 谎报（声明 10B、实际 8MiB）仍 413；
    合法的大 CL 在读取 body 前快速 413；坏 token 仍是 401 且 0 字节读取；
  - R7/F2/F3/F8：发送前先落 `pending`（driver 内可观察到）；只有 driver 调用
    抛错才落 `failed`；driver 后处理失败落 `unknown` 且响应 502 + 先核对；
    429 可重试错误落 `retryable`，同 key 重试会**真正重发**；legacy failed+
    retryable 回放降级为 502 非重试；`begin_receipt` 返回是否插入、lost-insert
    竞争下不调用 driver；成功落 `sent`；mark_sent 失败留 `pending` + 记录 msg_id；
    pending/failed 文案不出现“换 key 重发”的引导；
  - R8/F7：超大流式资源在读取过程中即被 413 中断并关闭流；限额内流返回完整字节；
    流中途错误映射 503；无限空 chunk 不挂死（连续 8 个 → 500）；慢而不断的流
    命中总时长上限 → 503；
  - F9/G3：回执清理挂到周期任务（启动时 + 每 6 小时），单次清理抛异常只记日志、
    循环继续，`startup()` 发现任务已停止会重建；README 明确 7 天过期语义；
  - F11：driver 未给 `caption_native_id` 时 `caption_msg_id=null`，不伪造
    `caption:<msg_id>` 逻辑键；
  - G1（repair r3）：只有 `429 rate_limited` 可重开同 key；driver 投递后抛
    `client_not_running` → 回执 `unknown` + 502 先核对 + 同 id 重试不再调 driver
    （用与 client_msg_id 无关的 outbound native id 证明不会产生第二条气泡）；
    legacy 非 429 的 `retryable` 行回放为 502 并拒绝自动重发；
  - G2（repair r3）：body 上限契约钉为「只统计被路由读取的 body；未读 body 由 ASGI
    server 高水位限流」——GET + 1 MiB body → 200 且中间件 0 字节读取；
  - G3（repair r3）：注入 `OSError` 到周期清理，循环仍存活并在下一周期继续执行。
- **Windows OCR driver（`test_windows_ocr.py`，25 个离线用例）**：
  - 版面层：分栏阈值（130/640）、按 y 聚类、中文空格归一化、capture JSON 解析、
    模块不 import Windows API/subprocess（纯离线）；
  - 会话：真实 fixture 解析出 5 个会话、name 框中心点击坐标、`name:<sha1[:16]>`
    chat_id、同名会话取最靠上并 warning；
  - 聊天区：标题解析、按 y 排序、`x1` 相对聊天区宽度 >55% 判定本人、消息不伪造
    逐条时间（batch）、逻辑键方向相关且稳定；
  - 写路径：默认关闭时 `capability_unsupported` 且 0 抓屏/0 动作；开启后一序列
    （paste_text/paste_file → enter）、3 次 1.5–4s 间隔、60s 冷却与过期重发、标题
    不匹配/目标不存在时中止且无粘贴回车、send-file 临时文件清理。

测试产物写到仓库内 `.tmp/wecom-bridge-tests-*` 并在结束时删除（本机 `pytest`
的 `tmp_path` 编号目录无法清理，与任务书陷阱 8 一致）。真实进程测试会在
`127.0.0.1` 上临时监听随机端口，结束后 `terminate`。

---

## 8. 目录结构

```
bridge/
├─ __init__.py
├─ __main__.py            # python -m bridge 便捷入口
├─ app/
│  ├─ main.py             # uvicorn 入口：模块级 app（启动即校验配置）
│  ├─ factory.py          # create_app(settings, driver=...) 工厂；docs 关闭
│  ├─ api.py              # 10 个路由（薄层）
│  ├─ auth.py             # /v1 中间件（token + CL 预检 + 被读取 body 的逐字节流式上限）
│  ├─ service.py          # 契约层：身份/回执状态机/分页/清洗/超时/错误映射/流式下载
│  ├─ registry.py         # SQLite msg_id 注册表 + 回执状态机（kind/status v3，事务化迁移）
│  ├─ identifiers.py      # 标识符字符集唯一真相（出站/入站/探针共用）
│  ├─ models.py           # 契约字段模型（extra=forbid）
│  ├─ errors.py           # BridgeError + 统一错误信封
│  ├─ config.py           # 环境变量 → Settings（空 token 失败；repr 脱敏）
│  ├─ timefmt.py          # RFC3339 序列化/解析
│  └─ drivers/
│     ├─ base.py          # async Driver Protocol + 数据类
│     ├─ mock.py          # 内置 mock（SQLite 持久化）
│     ├─ windows_ocr.py   # 实验性 Windows OCR driver（读 + 受控写，§10）
│     ├─ windows_ocr_layout.py # 纯离线 OCR 版面解析（无 Windows 依赖）
│     └─ __init__.py      # DRIVER_FACTORIES / create_driver
├─ tests/                 # pytest 用例（见第 7 节）
├─ requirements.txt       # 运行时依赖（全部已在 .venv，无需安装新包）
└─ README.md
```

---

## 9. 已知边界

- **不含生产级客户端驱动**：`mock` 是联调驱动；`windows-ocr`（§10）是实验性屏幕
  OCR 驱动，只适合人工验证/兜底；真正的企微客户端 API/UIA driver 属于后续阶段。
  `profile` 由 driver 自报（`mock` 报 `bridge`，OCR 报 `uia`）。
- **不含 Docker / 通道机部署**：启动方式就是上面的 uvicorn 命令。
- **单实例单 worker**：SQLite 注册表（WAL + `BEGIN IMMEDIATE` + busy 重试）可承受并发
  请求，但设计前提是**一个 bridge 进程**独占一个 `BRIDGE_DB_PATH`；不要用多 worker
  共享同一数据库文件。busy 重试是**请求级**的：3 秒 **busy 等待**预算（driver 耗时
  与慢但无锁的连接不计入），读路径 → `503 client_not_running`、写路径 →
  `502 send_failed`（见 §3.1）。多 worker 下 `begin_receipt` 的插入竞争会让第二个
  worker 不调用 driver（F8），但回执表本身仍是单实例假设。
- **保留期权衡**：`BRIDGE_RETENTION_DAYS` 默认 0（永久保留）。开启后会删除老 `msg_ids`，
  老消息再次轮询时可能拿到新 `msg_id` 并被 Relay 重复入库；只在 Relay 回溯窗口远小于
  保留期时开启。开启后老 `reply_to_msg_id` 会降级为 `quote_applied=false`（不再 400）。
- **回执保留 7 天（F9/G3）**：`send_receipts` 固定保留 7 天，sidecar 启动时清理一次并每
  6 小时再清一次（`RECEIPT_PURGE_INTERVAL_SECONDS`）。清理循环内部捕获所有异常并
  `logger.exception`，单次清理失败不会终止后续周期；`startup()` 发现任务已停止会重建。
  **7 天后该幂等键失效**：迟到的同一 `client_msg_id` 重试会被当成新发送而可能重复
  发消息；需要跨 7 天幂等的调用方必须自己保留结果，不能依赖 bridge 回执。
- **UI 串行队列未实现**：`/v1/health.queue_depth` 目前由 driver 返回（mock 恒 0）。
  真实 `uia` driver 需要自己串行化 UI 操作，本契约层不代管。
- **发送后回执绑定**：对没有原生 id 的 driver，本实现要求 driver 在
  `DriverSendResult/DriverSendFileResult.logical_key` 返回与轮询相同的逻辑键
  （见 §4.2 与 §6）；这是 driver 的职责，契约层只负责用该键分配稳定 `msg_id`。
  两者都给不出时 bridge 不生成兜底 key：driver 已被调用，响应是 502 `send_failed`
  + `[driver_contract_violation]` 固定前缀 + “先核对客户端”，回执落 `unknown`。
- **单条坏 id 是丢数据而不是修数据**：driver 返回超限或字符集非法（路径分隔符/
  `..`/NUL/空白）的 `chat_id`/`sender_id`/`resource_id` 时该条（或该资源）会被跳过
  并 warning，绝不截断；被跳过的 id 不注册，因此不会留下永远下载不到的附件引用。
  一页 50 条不会因 1 条坏 id 整体失败。
- **回执是 pending/sent/failed/unknown/retryable 状态机**：`unknown` 表示消息可能
  已送达、bridge 没能完成回执收尾，重试同一 `client_msg_id` 只会得到“先核对”的
  502；`pending` 同理（进程崩溃/落盘失败）；`failed` 是明确失败；`retryable` 仅由
  `429 rate_limited`（接收前拒绝）产生，同一 key 下次会真正重发。其它 retryable
  码在写路径一律按 `unknown` 处理（G1）。自动重试一律不会静默重发可能已送达的消息。
- **mock 数据是演示数据**：会话/联系人内容仅用于联调与探针验证，不代表任何真实身份。

---

## 10. Windows OCR driver（实验性：屏幕读取 + 受控写）

`bridge/app/drivers/windows_ocr.py` 是第二个真实 driver：在**没有客户端 API**时，
用 `scripts/wx_ocr_grab.ps1` 截取 WXWork 窗口并调用系统 `Windows.Media.Ocr`
（zh-Hans-CN）读屏；写路径默认关闭，开启后只做一次受控 UI 动作序列。纯解析逻辑在
`bridge/app/drivers/windows_ocr_layout.py`（无任何 Windows import，可离线测试）。

```powershell
$env:BRIDGE_TOKEN = "dev-token"
$env:BRIDGE_DRIVER = "windows-ocr"      # 读路径；要求 WXWork 主窗口可见/未登录态可读
.venv\Scripts\python.exe -m uvicorn bridge.app.main:app --port 8790
```

### 10.1 适用边界（先读再启用）

| 限制 | 说明 |
|---|---|
| **无稳定 ID** | `chat_id = name:<sha1(归一化会话名)[:16]>`，`msg_id = sc:` + 内容摘要；会话改名/同名会话会改变或碰撞身份。`capabilities.stable_ids=false`。 |
| **无逐条时间戳** | OCR 拿不到每条消息的真实时间；一次采集内的所有消息用同一个采集时间并声明 `ts_precision=batch`，`capabilities.per_message_ts=false`。 |
| **只能读当前屏幕** | 无历史/分页：`history_backfill=none`，`cursor` 不支持，一次最多读当前可见屏。窗口必须可见且未被遮挡/最小化。 |
| **OCR 有误差** | 中文错字、表情、引用、合并消息、代码块、头像/昵称归属都可能识别错误；群聊里的对方统一记为 `peer`，本人消息靠“行左边缘 > 聊天区宽度 55%”判定。 |
| **附件原始字节不可得** | OCR 只有像素，无法取得附件原始字节，因此 `file_original=false`；带附件的消息只能显示占位，`read_resource` 返回 `capability_unsupported`。需要附件请用真实 driver。 |
| **本人身份是占位** | OCR 读不到真实 userid/name，用 `BRIDGE_OCR_SELF_USERID` / `BRIDGE_OCR_SELF_NAME`（默认 `ocr-self` / `OCR 操作者`）占位。 |
| **写路径高风险** | 受控注入会以操作者身份真实发送；窗口失焦、会话被顶替、OCR 误读都可能发错会话。默认关闭。 |

能力声明（如实）：`profile=uia`、`stable_ids=false`、`per_message_ts=false`、
`history_backfill=none`、`file_original=false`、`send_receipt=false`、
`quote_reply=false`、`mentions=false`、`contacts=conversation_derived`、
`group_members=false`。因此 Relay 会自动走内容窗口去重/能力降级路径。

### 10.2 读路径

- `scripts/wx_ocr_grab.ps1` 输出 JSON（`ok/width/height/rect/lines`）；driver 用
  `subprocess` 调用它，不硬编码任何像素坐标。
- `windows_ocr_layout` 按行左边缘分栏：左导航 `<130`、会话列表 `130..640`、
  聊天区 `>=640`；按 y 聚类成行；中文 OCR 的空格（CJK 字符之间）会被归一化。
- 会话点击坐标 = **name 行 OCR 框中心**（`(x1+x2)//2, (y1+y2)//2`），绝不使用固定
  坐标；同名会话取最靠上的一个并 `warning`。
- 读消息前会点击目标会话、重新截屏，并校验聊天区标题与会话名一致，不一致返回
  `ui_not_found`（不返回错会话的数据）。
- `health` 用 `-NoOcr` 只确认窗口存在（不跑 OCR）；找不到窗口时 `state=client_not_running`。

### 10.3 写路径（默认关闭，显式开启）

未设置 `BRIDGE_OCR_ALLOW_WRITE=1` 时，`send_text` / `send_file` 直接返回
`400 capability_unsupported`，**不抓屏、不点击、不粘贴、不回车**。

```powershell
$env:BRIDGE_OCR_ALLOW_WRITE = "1"       # 显式开启受控写；默认不要设
```

开启后每次发送：

1. 抓取会话列表并解析目标 `chat_id`（找不到 → `ui_not_found`，不发送）；
2. 激活窗口、点击目标会话，**重新截屏 OCR 校验聊天区标题与会话名一致**，不一致
   → `ui_not_found` 中止，绝不盲发（此时尚未产生任何粘贴/回车）；
3. 严格一次动作序列：激活 → 点击会话 → 粘贴 → 回车；相邻动作之间插入
   **1.5–4s 随机间隔**；
4. 同一 `chat_id` **60s 冷却**，冷却内再次发送返回 `429 rate_limited`；
5. `send_text` / `send_file` 不提供引用、@、发送回执能力（`quote_applied=false`，
   `send_receipt=false`）；`client_msg_id` 的幂等由 bridge 回执层负责。

风险提示：这是**模拟操作者输入**的写路径，可能触发客户端风控/发错会话；只在人工
值守、窗口独占的通道机上短期使用，不要与日常人工操作并发。

### 10.4 测试

`bridge/tests/test_windows_ocr.py` 用真实抓取的 fixture（`bridge/tests/fixtures/`）
覆盖：会话列表解析、同名会话消歧、name 框中心点击坐标、聊天区左右判定、中文归一化、
标题不匹配中止、写路径默认关闭、动作序列/随机间隔/60s 冷却、send-file 临时文件清理
等 25 个离线用例——不启动 PowerShell、不需要正在运行的企微客户端。
