# Relay 项目 · 新会话启动提示词（2026-12-10 交接）

> 整段复制到新会话即可。

---

## 一、项目与硬约束

仓库 `D:\relay-workspace`。**Relay**：多平台 IM 统一工作台（FastAPI + React），聚合飞书/钉钉/企微的消息、待办、文件、联系人。

比赛：智能应用创新开发大赛 · 赛题 A。**决赛 12 月 20 日，今天 12 月 10 日——剩 10 天。**

用户是唯一开发者，中文交流，**要证据不要含糊**。

---

## 二、当前真实状态（2026-12-10 12:40 实测）

| 项 | 值 |
|---|---|
| HEAD | `5dc7e0e`（自 12-01 未变） |
| 工作树 | **90 项 dirty**（既有未提交，**禁止回滚**） |
| backend 测试 | **395 passed** |
| bridge 测试 | **282 passed**（单独跑） |
| 前端构建 | 通过 |
| alembic | **`f5a7c9d1e3b2`** |
| 数据库 | `data/feishu_trial.db`，integrity ok |
| 数据量 | messages **477** / files **66** / tasks 8 / reads 26 / accounts 7 / users 6 |
| 服务 | `127.0.0.1:8000` 运行中（PID 42872） |
| **dws 登录态** | ❌ **失效**（`authenticated: false`） |

平台消息分布：飞书 378 / 钉钉 73 / 企微 26。**飞书是唯一活跃通道**，钉钉和企微因为没有 dws 登录、企微有平台限制，近期无新活动。

---

## 三、两条铁律（上一轮我踩了 8 次）

### 铁律 1：复杂脚本必须写成 `.tmp\xxx.py` 再执行，禁止内联

PowerShell **会剥离内联引号**，导致 `python -c "..."` 里出现 `SyntaxError: unterminated string literal`。哪怕只是「查一下数据库」也要写文件。

```powershell
# 错：会被剥离引号
.\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('data/x.db')"

# 对：写成文件
.\.venv\Scripts\python.exe .tmp\probe.py
```

### 铁律 2：备份 SQLite 必须用 `backup()` API，禁止文件复制

数据库是 **WAL 模式**（有 `-wal` / `-shm` 边车，实测 WAL 有 2.3MB）。`Copy-Item` 只能拿到主文件，**会漏数据**（我实测拿到 373 条而非 389 条）。

```python
source = sqlite3.connect(src); dest = sqlite3.connect(dst)
source.backup(dest)   # 正确
```

**回滚同理**：恢复时必须连 `-wal` / `-shm` 一起处理，否则旧 WAL 会污染恢复结果（我实测：保留旧 WAL → 版本仍是迁移后，回滚静默失败）。

---

## 四、环境坑

1. **本机只有 PowerShell 5.1，没有 `pwsh`** — 用 `powershell`
2. **前端构建必须设 TEMP/TMP**，否则 esbuild 报 `Access is denied`：
   ```powershell
   $env:TEMP="D:\relay-workspace\.tmp\esbuild"; $env:TMP="D:\relay-workspace\.tmp\esbuild"
   ```
3. **Python 输出中文可能 GBK 解码失败** — 加 `sys.stdout.reconfigure(encoding="utf-8")`，subprocess 用 `encoding="utf-8", errors="replace"`
4. **数据库是 `data/feishu_trial.db`，不是 `data/app.db`**
5. **`dws` 不在 PATH** — 必须用完整路径（这条我上一轮给错了命令，白费用户时间）

---

## 五、两套测试必须分开跑（**新发现**）

```
backend 单独跑：395 passed  ✅
bridge  单独跑：282 passed   ✅
一起跑：       2 failed      ❌
```

合并执行时 `bridge/tests/test_p3_hardening.py` 有 2 个用例失败（`test_f2_journal_write_failure_after_send_keeps_pending_and_blocks_resend`、`test_g3_housekeeping_loop_survives_a_failed_sweep`）。

**这是测试隔离问题，不是功能缺陷**（单独跑全绿）。验证时请**分开跑**：
```powershell
.\.venv\Scripts\python.exe -m pytest backend/tests -o addopts= -q
.\.venv\Scripts\python.exe -m pytest bridge/tests -o addopts= -q
```

---

## 六、上一轮（12-07~12-09）做完了什么

### A. 三平台身份统一
所有发送改成本人身份（飞书 user token / 钉钉 dws user / 企微 aibot），实测通过。

### B. 23 条加固 + 12 条再加固
`docs/HARDENING_REPORT_2026-12-03.md`

### C. 三个创新功能
`docs/INNOVATION_ABC_REPORT.md`
- **A 人物视图**：`/api/people` 跨平台聚合同一人
- **B 健康预检**：顶部常驻健康条 + 可复制修复命令
- **C 智能提取**：DeepSeek LLM + 正则降级

### D. 会话隐藏/删除 + 待办提醒
`docs/CONV_HIDE_DELETE_REMINDER_REPORT.md`
- 隐藏：保留消息、列表不显示、**搜索可见**
- 删除：删消息、**保留文件与待办**、需 `?confirm=true`
- 提醒：设截止时间时设提前量（默认 30 分钟），顶部常驻横幅

**首次数据库迁移** `f5a7c9d1e3b2`，`downgrade` 真实可逆。

---

## 七、上一轮发现的 6 个真实缺陷（都是「测试全绿但行为不对」）

| # | 缺陷 | 关键点 |
|---|---|---|
| 1 | 飞书群聊发文件**静默降级机器人** | 探针实跑 `auth=[USER,TENANT,TENANT]` |
| 2 | 钉钉镜像**消息永久丢失** | `_last_poll` 无条件推进 |
| 3 | 健康条下发**不可执行的 dws 命令** | `dws` 不在 PATH |
| 4 | **ORM 删除把文件全删光** | `cascade="all, delete-orphan"` 与 `ON DELETE SET NULL` 冲突；实测 ORM 47→36、Core 47→47 |
| 5 | **保留的文件从界面消失** | `/api/files` 按 `message_id IS NOT NULL` 过滤 |
| 6 | **`env.py` 让演练迁移不可能** | 忽略调用方 URL，永远读 `.env` → 进程内调 alembic 必迁移真实库 |

---

## 八、我上一轮犯的错（引以为戒）

1. `Copy-Item` 备份 SQLite → 漏 WAL 数据
2. 给了「看着合理但跑不了」的命令（裸 `dws`）— **只验证了 `--help` 参数存在，没验证整条能跑**
3. 验证删除语义用裸 SQL → 绕过 ORM，得假结论
4. 误判 `_check` 吞错误（实际有 `errcode != 0` 检查）
5. 误判 `action` 端点不 publish（实际在 service 层已发）

---

## 九、当前未完成 / 需要用户做

### 1. dws 重新登录（阻塞钉钉）

```powershell
$env:DWS_CONFIG_DIR = "D:\relay-workspace\.dws"
& "D:\relay-workspace\.tools\node_modules\dingtalk-workspace-cli\vendor\dws.exe" auth login --recommend
```

验证看到 `"authenticated": true`。**登录态约 2 小时失效**，需反复重登。

### 2. 企微两道平台墙（代码解决不了）

| 问题 | 能否解 |
|---|---|
| 通讯录同步报 60020 | 家宽动态 IP 不在「企业可信IP」→ 需固定 IP |
| 机器人「仅个人使用」 | **能解**：企微 → 工作台 → 智能机器人 → 管理 → 可使用权限 → 管理授权 → **消息 → 取消授权** |

### 3. 隐藏语义待用户确认
当前：新入站消息**自动取消隐藏**（否则消息静默丢失）。替代方案 B：永远隐藏（但新消息看不到）。

### 4. 调试残留待清理（可选）
- 2 条 `relay probe`
- `TestUserB` / `测试壬` 失败记录（`errCode=93006 invalid chatid`，因为把显示名当 ID）

---

## 十、能力边界（答辩时如实说）

| 平台 | 收消息 | 发消息 | 通讯录 |
|---|---|---|---|
| **飞书** | ✅ UAT 镜像 | ✅ 本人身份 | ✅ |
| **钉钉** | ✅ dws 轮询 | ✅ 本人身份 | ✅ |
| **企微** | ⚠️ 仅「发给机器人」/群里 @ | ✅ aibot | ❌ IP 白名单 + 未认证租户 |

**企微完整消息接收需「会话存档」**：企业认证（¥300 + 营业执照）+ 可信域名（ICP 备案主体一致）+ 付费开通 + 固定 IP。**四项缺一不可，10 天内补不齐。**

---

## 十一、常用命令

```powershell
# 启动
$env:TEMP="D:\relay-workspace\.tmp\esbuild"; $env:TMP="D:\relay-workspace\.tmp\esbuild"
cd D:\relay-workspace
.\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000

# 测试（分开跑！）
.\.venv\Scripts\python.exe -m pytest backend/tests -o addopts= -q
.\.venv\Scripts\python.exe -m pytest bridge/tests -o addopts= -q

# 前端
cd frontend
$env:TEMP="D:\relay-workspace\.tmp\esbuild"; $env:TMP="D:\relay-workspace\.tmp\esbuild"
npm run build

# 迁移
.\.venv\Scripts\python.exe -m backend.app.migrate
```

---

## 十二、给新会话的第一句话

> 读 `HANDOFF_2026-12-09.md` 和 `HANDOFF_PROMPT_2026-12-10.md`。
>
> 当前：HEAD `5dc7e0e`、backend **395 passed**、bridge **282 passed**（**两套必须分开跑**，一起跑会有 2 个隔离问题）、alembic `f5a7c9d1e3b2`、90 项未提交改动（**不要回滚**）、数据库 messages 477 / files 66。
>
> **两条铁律**：① 复杂脚本写 `.tmp\xxx.py`，禁止内联；② 备份/回滚 SQLite 用 `connect().backup()`，必须处理 `-wal`/`-shm`。
>
> **先说清楚**：dws 当前未登录（`dws` 不在 PATH，要用完整路径），钉钉功能需重新授权。
>
> 决赛 12/20，剩 10 天。**建议优先整体回归，不要加新功能**——89→90 项 dirty 改动量很大，需确认没有互相干扰。
