# 项目上下文交接（2026-12-01）

> 新对话开始时，请第一件事读取本文件 + `docs/QUALITY_HARDENING_2026-12-01.md` + `docs/FEISHU_HARDENING_INTEGRATION_2026-12-01.md`（飞书硬化集成汇总）。

---

## 1. 一句话定位

**Relay** 是一个多平台 IM 统一工作台（FastAPI + React），把飞书、钉钉、企业微信的消息、待办、文件、联系人收进一个 Web 工作台，支持统一会话、业务闭环（消息→待办→状态回写）、自动回复、文件中心。

仓库：`D:\relay-workspace`。用户是唯一开发者。初赛 **91 分、57 支队伍第 3 名**。

比赛：**智能应用创新开发大赛 · 赛题 A（多平台连接器与统一消息管理）**。初赛已过；决赛 **12 月 20 日**，要求在指定纯净服务器上零依赖启动、实时演示完整业务闭环、提交 ≤15 页文档 + 独立部署包 + 5-8 分钟演示视频。

---

## 2. 项目现状（功能盘点结论）

### 已完成且闭环
| 能力 | 状态 |
|---|---|
| 账号：邮箱密码注册/登录/改密、PBKDF2、JWT、三平台 OAuth、身份合并/解绑/迁移 | 完整 |
| 统一会话：三平台标准格式入库、未读/已读、全文搜索、上下文 | 完整 |
| **业务闭环（核心 30 分）**：消息→待办→状态回写→跨平台传播、防回音、幂等 | 满分级 |
| 自动回复：关键词/兜底、冷却、模板、附件、命中日志 | 完整（**规则引擎，非 LLM**） |
| 文件中心：三平台附件、SHA256 存储、预览、懒下载、打开统计 | 完整 |
| 实时：WebSocket + 前端 5s 轮询 | 完整 |
| 韧性：平台限速、幂等重试、退避、掉线状态机 | 完整 |
| 飞书本人身份：UAT 全套（本人会话镜像、发文本/文件、下载资源、任务订阅） | 完整 |
| 钉钉本人身份：dws CLI 全套（本人会话镜像、发文本/@/引用、资源下载、待办事件） | 完整 |
| 企微 aibot：官方 WebSocket 单聊文本/图片/PDF 收发 | 完整（P0-lite） |

### 关键路径
- 入口：`backend/app/main.py:create_app()` → `build_registry()` → `RealtimeManager`/`RunnerManager` → `ingest.py` 统一入库 → `EventBus` → `/ws`
- 平台：`backend/app/platform/{feishu,dingtalk,wecom,mock}.py`，统一 `PlatformAdapter` 接口
- 配置：`settings` + `PlatformConfig` 表(Fernet 加密) + `reload_channels()` 热加载
- 迁移：`backend/app/migrate.py`，head `e3f4a5b6c7d8`；**只有 `start.ps1` 会跑迁移**

### 测试基线（2026-12-01 飞书硬化集成后复跑实测）
- backend pytest：**151 passed**（原基线 110 + 新增 `backend/tests/test_feishu_hardening.py` 41 个用例；三条 verbatim verify 命令复跑 exit 0）
- bridge pytest：**282 passed**（+1 条既存 starlette/anyio DeprecationWarning，非失败；未回退）
- 前端 npm run build：通过（vite 6.4.5，1658 modules，✓ built）
- 注意：本机 esbuild 构建需把 TEMP 指到工作区：`$env:TEMP="$PWD\.tmp\esbuild"`
- 更细的三套命令输出、字节绑定（test_feishu_hardening.py SHA256 `f28809c8…`）与复核结论见 `docs/FEISHU_HARDENING_INTEGRATION_2026-12-01.md`。

### 飞书硬化状态（2026-12-01，relay-feishu-hardening 团队）
- 三路独立审查 → 定稿 **23 条必修 + 14 条不修** → 23 条全部落地并各配回归测试 → 复核先打回 3 条 high 测试假阳性、纯测试侧修复后独立复核 `verdict=pass`；结论已重绑到当前工作树字节。**已修/明确不修/受本 Session 限制未能做**三类严格分列，详见上述集成报告。
- 硬约束遵守：未新增 Alembic/schema 迁移（versions 6→6）、未改 `models.py`/`migrate.py`/其他平台适配器/`bridge/`/真实凭据；工作树为「已验收未 commit」的 dirty 状态（HEAD=`5dc7e0e`），基线=工作树当前状态，未回滚/未清理。
- 前端三态、会话发送 502、身份路由、分页、镜像隔离、文件上限等修复只经 `npm run build` + pytest + reviewer 复核 diff 验证；**未做真实飞书/企微 OpenAPI 联调、未校验生产凭据、未做浏览器 UI 手工点验**。生产应用后台是否已勾选新 OAuth scope 仍属「待验证」。

---

## 3. 企微「本人身份」探索的结论（重要，别重复踩坑）

用户对此投入很大、很执着，但已实测证明：

| 路径 | 结论 |
|---|---|
| Windows UI 自动化发送（mouse_event / SendInput） | **彻底死亡**：窗口前台✓、坐标✓、无 DPI 缩放✓、SendInput 返回 2✓，但企微界面零响应——低级钩子丢弃注入事件，曾弹「当前设备环境异常」触发风控验证 |
| 被动截图 + OCR 读 | 可用但只能读会话名/最后一条；**点开会话读全文也要点击→同样死** |
| 本地数据库直读 | 全密文（wxSQLite3 AES-128-CBC，16 字节 raw key） |
| 内存提取密钥 | `OpenProcess` 返回 Access Denied（err=5），**需管理员权限**；即使成功也只能读不能发 |
| DLL 注入内部函数 | 唯一能在 Windows 真发送的软件路径，需逆向或买现成组件（几百元），有封号风险 |
| 安卓真机无障碍 | 未实测，与 Windows 注入不同，需一台手机 |
| iPad 协议商业服务 | 能完整收发但当前是风控重点打击对象 |

**我的强烈建议（已告知用户）**：赛题 A 只要求"至少两个平台 + 官方 API/Webhook"，飞书+钉钉已满分满足；企微本人身份不是评分点，且非官方路径与赛题技术路线相悖。**冻结这条线，冲刺决赛的部署+演示+文档**。用户尚未正式拍板，但最近一轮已同意"先优化已有功能、挑细节防 bug"，说明事实上已收敛。

### 与企微本人身份相关的既有资产（保留，不删）
- `backend/app/services/wecom_mirror.py`（P0 Relay 侧，12 测试）
- `backend/app/platform/wecom.py` 的 personal 分支
- `bridge/`（P2 契约服务端，282 测试，含 `windows-ocr` driver，写路径默认关闭）
- `scripts/wx_ocr_grab.ps1`（截屏+Windows OCR）
- 文档：`docs/wecom-personal-channel-design.md`（584 行）、`docs/wecom-p0-taskboard.md`（461 行）、`docs/wecom-p1-spike.md`
- 这些在文档里是"探索性工程实践"的证据，能撑起创新叙事，不浪费。

---

## 4. 2026-12-01 质量打磨（刚做完，别重复）

详见 `docs/QUALITY_HARDENING_2026-12-01.md`。修了 10 个真实隐患：

1. `send.py` 企微 `chat_type` 无条件判 direct → 改从最近入站消息推断
2. 发文件 `chat_id` 为空导致 `platform_chat_id=NULL`→ 消息被会话列表过滤 → 统一用 handle 兜底
3. 发文件未透传 `chat_id` 给 adapter → 企微群聊发错会话 → 已透传
4. `wecom.py reply_text` 群聊无 chat_id 回退 sender → 回复发到成员私聊 → 改为抛 `wecom_reply_chat_missing`
5. 半配置（enabled 但无 url/token）误走 personal → 新增共享谓词 `wecom_personal_ready()`，send.py/files.py 统一
6. `asyncio.CancelledError` 绕过 `except Exception` → pending 永久卡住 → 显式捕获标 failed 后 re-raise
7. `MessageItem` 两态渲染把 pending 显示成"已发送" → 补三态 + CSS
8. `start.ps1` pip/npm/build 不查退出码、`--host 127.0.0.1` 硬编码 → 加 `Assert-LastExit`、强制构建、HOST/PORT 走环境变量、仅 loopback 自动开浏览器
9. `.env.example` 补 9 个缺失字段
10. README 硬数字 93→105、三态表述、去掉无依据的 APIPost 100%

新增回归测试：`backend/tests/test_quality_hardening.py`（5 个用例）。

**明确不修的遗留**（有理由，别重复审）：`ProcessedEvent` 无 owner 列（需迁移，多用户默认关）；`ENCRYPTION_KEY` 从 SECRET_KEY 派生（已在 .env.example 加警告）；直接 uvicorn 不跑 Alembic（start.ps1 已正确跑）；并发 TOCTOU；飞书/钉钉镜像 sender_id 缺失误判；api.ts 4 个死方法。

---

## 5. 需要用户办的事（我无法代劳）

1. **轮换 `.env` 里的真实平台 Secret**：审查发现 `.env` 含疑似真实凭据（已脱敏的占位 ID 等）。git 已正确忽略不会误提交，但工作树里有明文。决赛部署应从 `.env.example` 复制填写，**不要整目录拷贝**。
2. **确定 Docker/部署策略**：目前**没有 Dockerfile / docker-compose**，这是决赛最大失分点（20 分维度 + 红线）。本机无 docker 命令，写了无法在此验证，但可以写文件让用户在目标机器上验证。
3. **准备 15 页决赛文档 + 5-8 分钟演示视频**：docs/ 下有初赛提交包 v4/v5、`演示视频脚本.md`、`docs/demo/` 素材可复用。注意 `.gitignore:47 docs/*` 忽略所有设计文档（只有 readme/ 例外），需要决定是否放行。

---

## 6. 用户沟通风格与偏好

- 中文交流，重视"详细严谨"，讨厌含糊和凭空猜测。
- 会追问"会不会影响其他平台"、"还剩多少没做"、"有没有其他方法"——回答要诚实、给证据、不哄。
- 对企微本人身份有沉没成本情结，但已接受"先优化已有功能"的收敛路线。
- 喜欢用 AgentTeams 多智能体并行（已用过多轮，效果很好：审查/盘点/实现/验证分工）。
- 自动生成的 repair 任务 `inScope` 会出错（从 finding 文本抽路径片段如 `pending/failed`、`README.md`），遇到"repair cannot complete: X is undeclared"直接 `agent_teams_amend_task` 把 inScope 改成目录级，再 `reassign_task` 让它用新 attempt 重新提交（不要让它重做实现）。

---

## 7. 如果继续开发，建议顺序

1. **Docker 部署包**（决赛红线 + 20 分维度）：写 `Dockerfile`（多阶段：node 构建前端 → python 运行时）、`docker-compose.yml`、`.dockerignore`；`ENCRYPTION_KEY` 显式固定；数据卷持久化 `data/`；健康检查 `/api/health`。本机没 docker 可写但需用户在目标机验证。
2. **业务闭环演示脚本**：飞书收消息 → 统一工作台阅读 → 转待办 → 回复 → 状态回写飞书，全程可现场演示。
3. **决赛文档**：≤15 页，突出闭环图、架构图、接口定义、部署指南、AI 服务说明（注：当前是规则引擎，若要拿 AI 那 10 分需明确 LLM 集成位置或诚实说明）。
4. **企微 aibot 稳定化为第三平台**（+3 附加分）。

---

## 8. 关键文件索引

| 用途 | 路径 |
|---|---|
| 项目总览 | `README.md` |
| 质量打磨记录 | `docs/QUALITY_HARDENING_2026-12-01.md` |
| 飞书硬化集成汇总 | `docs/FEISHU_HARDENING_INTEGRATION_2026-12-01.md` |
| 赛题 A 要求（已读） | `<赛题文档，未入库>`（用 office-docx skill 读取） |
| 企业微信设计 | `docs/wecom-personal-channel-design.md` |
| 企微 P0 任务书 | `docs/wecom-p0-taskboard.md` |
| 企微 P1 spike 手册 | `docs/wecom-p1-spike.md` |
| bridge README | `bridge/README.md` |
| 初赛提交包 | `docs/submission_kit_v5/` |
| 演示视频脚本 | `docs/demo/演示视频脚本.md` |
| 测试入口 | `scripts/run_tests.py`（Windows 沙箱目录模式修复） |
| 启动脚本 | `start.ps1`（刚加固） |
| 测试基线 | backend 151 / bridge 282 / frontend build（2026-12-01 飞书硬化后） |
