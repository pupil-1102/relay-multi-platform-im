# Relay 项目 · 新会话启动提示词（2026-12-03 交接）

> 直接整段复制到新会话即可，不需要再重复需求。

---

## 一、项目背景

仓库：`D:\relay-workspace`。**Relay** 是一个多平台 IM 统一工作台（FastAPI + React），把飞书、钉钉、企业微信的消息、待办、文件、联系人收进一个 Web 工作台。

比赛：智能应用创新开发大赛 · 赛题 A。初赛 91 分 / 57 支队伍第 3 名。决赛 12 月 20 日。

用户是唯一开发者，中文交流，重视严谨与证据，讨厌含糊和凭空猜测。

---

## 二、当前代码状态（2026-12-03 实测）

- `HEAD` = `5dc7e0e`，工作树有大量**已验收但未 commit** 的改动（这是既定状态，**不要回滚/清理**）
- 测试基线：**backend 163 passed / bridge 282 passed / 前端 build 通过**
- 服务运行中：`http://127.0.0.1:8000`（PID 64392，`/api/health` 返回 200）

### 已知的「既有 dirty」不是本轮改动
`wecom.py`、`start.ps1`、`.env.example`、`README.md`、`platform_config.py`、`realtime.py`、`resilience.py` 等的 M 状态早于本轮。判断越界要用**内容哈希/快照**比对，不能用 `git diff`。

---

## 三、本轮已完成（本次会话成果）

### 核心需求：全部发送改为本人身份

用户明确要求：**私聊和群聊都必须是本人身份发出**，飞书和钉钉都要。

已实现并**实测验证**：

| 场景 | 状态 |
|---|---|
| 飞书私聊 | 本人 ✅（原本就是） |
| 飞书群聊文本 | 本人 ✅（原为机器人）实测 `om_x100b7e2485e35ca4ce79c8ae24aee1d` |
| 飞书群聊文件 | 本人 ✅ |
| 钉钉私聊 | 本人 ✅ dws `--identity user` |
| 钉钉群聊 | 本人 ✅ 实测 3 条 `sent` |
| 钉钉群聊文件 | 本人 ✅（原 `as_user` 参数被完全忽略） |
| 钉钉 @提及 | 本人 ✅ |

### 改动文件

- `backend/app/config.py` — 新增 `group_send_as_user: bool = True`（回退开关）
- `backend/app/services/send.py` — 群聊走本人身份（文本+文件）；钉钉不误求 user token；单聊不再强制 `cid`
- `backend/app/platform/dingtalk.py` — 新增 `_dws_send` / `_user_target_args` / `_send_file_as_user` / `_resolve_mention_open_ids`；`send_file` 真正支持 `as_user`；删除重复的 `_send_group_with_mentions`
- `backend/tests/test_operator_identity.py` — **新增 9 个回归测试**
- `.env.example` — 补 `GROUP_SEND_AS_USER` 说明

### 顺手修掉的 2 个真实 bug

1. **dws 回执解析**：dws 输出多行格式化 JSON，原代码 `json.loads(raw_text.splitlines()[-1])` 只拿到 `}`，导致 `platform_msg_id` 丢失 → 改为解析完整 JSON
2. **钉钉 `send_file` 的 `as_user` 参数被忽略** → 文件永远走机器人

### 更早一轮（飞书硬化，已归档）

23 条必修缺陷 + 14 条不修，见 `docs/FEISHU_HARDENING_INTEGRATION_2026-12-01.md`。新增 `backend/tests/test_feishu_hardening.py`（41 用例）。

---

## 四、未完成 / 下一步要做的事

用户的原话需求：

> **「先确保飞书模块的功能完全没问题了，再开始找出钉钉的问题再进行修复，也可以认真思考有哪里可以改进的，并进行改进」**

已经设计好 8 成员 / 8 任务的团队计划（**已暂存但未审批**，新会话需重建）：

```
阶段一 · 飞书彻底验收
  t1 飞书模块全面验收与缺陷审查

阶段二 · 钉钉排查 + 改进评估（并行）
  t2 钉钉模块问题排查
  t3 可改进点评估
      ↓
  t4 飞书验收结论与钉钉必修清单定稿（requirements）
      ↓
阶段三 · 修复与改进
  t5 钉钉缺陷修复与改进项实施（独占写权限）
      ↓
  t6 独立验证 → t7 独立代码复核 → t8 集成汇总
```

角色：`feishu-auditor`、`dingtalk-auditor`、`improvement-scout`、`triagist`、`implementer`、`verifier`、`reviewer`、`integrator`

### 已发现、待团队深入排查的钉钉线索

- **dws 登录态短命**：11:54 登录 → 14:38 失效（约 2.7 小时），报 `MCP token exchange failed: invalidParameter.authCode.notFound`。用户已再次登录，当前 `authenticated: true`
- `config.py` 的 `dingtalk_user_reply_enabled` 与实际发送路径是否脱节
- `_dws_send` 的错误分类：未登录 vs 业务失败 vs 超时
- 镜像轮询失败时的降级与重试

---

## 五、环境坑（务必知道，否则会浪费时间）

### 1. dws 登录必须用**管理员终端**
普通终端会失败。原因已用对照实验证实：**运行环境对 Python 进程树的注册表写入有限制**——顶层 PowerShell 能写 `HKCU\Software\...`，但由它派生的 Python/PowerShell 都返回 `WinError 5`。dws 最后一步写 token 到 keychain（注册表）就卡在这里。

登录命令（**管理员 PowerShell 窗口**，不是通过 agent）：
```powershell
$env:DWS_CONFIG_DIR = "D:\relay-workspace\.dws"
& "D:\relay-workspace\.tools\node_modules\dingtalk-workspace-cli\vendor\dws.exe" auth login --recommend
```

验证：
```powershell
$env:DWS_CONFIG_DIR = "D:\relay-workspace\.dws"
& "D:\relay-workspace\.tools\node_modules\dingtalk-workspace-cli\vendor\dws.exe" auth status --format json
```
看到 `"authenticated": true` 即可。

注意事项：
- **不要**加 `--profile default`（profile 名不是 `default`，会报 not found）
- Relay 读的是 `DINGTALK_DWS_CONFIG_DIR=D:\relay-workspace\.dws`，登录时必须用同一个 `DWS_CONFIG_DIR`
- 登录态约 2~3 小时失效，需反复重新授权

### 2. 前端构建必须把 TEMP 指到工作区
```powershell
cd D:\relay-workspace\frontend
$env:TEMP="D:\relay-workspace\.tmp\esbuild"
npm run build
```
否则 esbuild 会因系统 TEMP 目录权限报 `Access is denied`。

### 3. 启动服务
```powershell
$env:TEMP="D:\relay-workspace\.tmp\esbuild"
$env:TMP="D:\relay-workspace\.tmp\esbuild"
powershell -NoProfile -ExecutionPolicy Bypass -File "D:\relay-workspace\start.ps1"
```
`start.ps1` 会：建 venv → 装依赖 → **强制重建前端** → 跑 Alembic 迁移 → 起 uvicorn（默认 `127.0.0.1:8000`，读 `.env` 的 HOST/PORT）。

### 4. 本机只有 Windows PowerShell 5.1，没有 `pwsh`
调用脚本用 `powershell`，不是 `pwsh`。

### 5. 数据库是 `data/feishu_trial.db`
`.env` 里 `DATABASE_URL=sqlite+aiosqlite:///./data/feishu_trial.db`。**不是** `data/app.db`（那是默认 demo 库）。

### 6. PowerShell 引号陷阱
嵌套引号/括号在 `pwsh -Command` 里极易被剥离。写复杂脚本请**写成 `.tmp\xxx.py` 文件再执行**，不要内联。

---

## 六、当前会话的模型约束（重要）

实测本 Session：**唯一允许的子模型是 `workbuddy/deepseek-v4.1-flash`**。
`hy4std`、`hy4flash`、`hy4flash-free`、`kimi-k3.1-pro` 全部返回 `not allowed for this Session`，`openai`/`anthropic`/`deepseek` provider 也不被允许。

**新会话的授权可能不同**——开工前请先跑 `list_subagent_models()` 确认，再决定成员模型。不要假设旧结论成立。

用户希望「多个不同大模型加入团队以提升质量与效率」。如果新会话仍未授权异构模型，**如实告知，不要假装做到了**；质量靠角色分工 + 独立审查 + mutation 反证来保证。

---

## 七、工作纪律（本轮踩过的坑，务必遵守）

1. **测试全绿 ≠ 修复有效**。每条关键修复都要做 mutation 反证：回退修复后对应测试必须 FAILED。
2. **先读代码再改**，不要凭日志猜。
3. **诊断要拿到硬证据**：查数据库、查真实回执、做对照实验，不轻信报错文字。
4. **不要覆盖/回滚用户的既有未提交改动**。
5. 任务契约（inScope）要提前列全，否则实现者会撞「undeclared」卡死；必要时用 `agent_teams_amend_task`。
6. 服务重启前先确认端口 PID，再终止，不误杀其它进程。
7. 改动后跑全量三件套：backend pytest / bridge pytest / 前端 build。

---

## 八、常用验证命令

```powershell
# backend
cd D:\relay-workspace
.\.venv\Scripts\python.exe scripts\run_tests.py -o addopts= -q

# bridge
.\.venv\Scripts\python.exe -m pytest bridge/tests -o addopts= -q

# 前端
cd D:\relay-workspace\frontend
$env:TEMP="D:\relay-workspace\.tmp\esbuild"
npm run build
```

`scripts\run_tests.py` 是 Windows 沙箱兼容包装器（修正 tmp 目录 0700 权限问题），不是项目逻辑。

---

## 九、给新会话的第一句话建议

> 读 `CONTEXT_HANDOFF.md`、`docs/FEISHU_HARDENING_INTEGRATION_2026-12-01.md`。然后按上面的团队计划开工：先飞书彻底验收，再钉钉排查修复，最后改进项。开工前先 `list_subagent_models()` 确认可用模型。
