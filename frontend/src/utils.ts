import type { Message, Platform, PlatformHealth, PlatformHealthItem, TaskStatus } from "./types";

export const platformMeta: Record<Platform, { label: string; color: string; soft: string; short: string }> = {
  feishu: { label: "飞书", color: "#3370ff", soft: "#eaf0ff", short: "飞" },
  dingtalk: { label: "钉钉", color: "#f26b1d", soft: "#fff1e8", short: "钉" },
  wecom: { label: "企业微信", color: "#1a9d5a", soft: "#e8f7ef", short: "企" },
};

/** 平台健康展示色调：与后端 level 对齐；令牌剩余不足 30 分钟时前端提前预警。 */
export type HealthTone = "ok" | "warning" | "error" | "unknown";

/** 与后端 `_EXPIRING_SOON_SECONDS` 对齐（30 分钟）。 */
export const HEALTH_TOKEN_WARN_SECONDS = 30 * 60;

/**
 * 侧栏、健康条共用的平台色调判定，避免同一屏上「3/3 个平台已连接」与
 * 「1 项待处理」各说各话：后端 level 是主依据，令牌 ≤30 分钟时前端升级为
 * warning/error，`needs_reauth` 视为 error。
 */
export function platformHealthTone(item: PlatformHealthItem): HealthTone {
  // 后端 `unknown_health` 兜底：overall=unknown，三行 channel="unknown"、
  // level="ok"、reasons=["probe_failed"]。这种「探针没跑成」不能算正常。
  if (item.channel === "unknown") return "unknown";
  if ((item.reasons || []).includes("probe_failed")) return "unknown";
  if (item.level === "error") return "error";
  const expiresIn = item.account?.expires_in_seconds;
  if (typeof expiresIn === "number" && expiresIn <= HEALTH_TOKEN_WARN_SECONDS) {
    return expiresIn < 0 ? "error" : "warning";
  }
  if (item.account?.needs_reauth) return "error";
  if (item.level === "warning") return "warning";
  // 后端未给出可识别的 level（旧版本、未知枚举）时既不能当作正常，也不能
  // 武断地当作错误；按「未知」计入待处理提示。
  if (item.level === "ok" || !item.level) return "ok";
  return "unknown";
}

/** 健康条与侧栏共用的平台行列表；按后端返回的键，不写死平台。 */
export function healthPlatformEntries(
  health: PlatformHealth | null | undefined,
): Array<[string, PlatformHealthItem]> {
  return Object.entries(health?.platforms || {});
}

/** 需要用户处理的平台（warning / error）。 */
export function healthAttentionEntries(
  health: PlatformHealth | null | undefined,
): Array<[string, PlatformHealthItem]> {
  return healthPlatformEntries(health).filter(([, item]) => platformHealthTone(item) !== "ok");
}

/**
 * 整体色调。后端 overall 为 unknown 时保持未知；否则以各平台实际展示
 * 色调取最严重的一项，保证「全部正常」不会和「N 项待处理」同时出现。
 */
export function healthOverallTone(health: PlatformHealth | null | undefined): HealthTone {
  if (!health) return "unknown";
  if (health.overall === "unknown") return "unknown";
  const tones = healthPlatformEntries(health).map(([, item]) => platformHealthTone(item));
  if (tones.includes("error")) return "error";
  if (tones.includes("warning") || tones.includes("unknown")) return "warning";
  // 防御后端组合：overall 已标 degraded/error 但各行 level 尚未跟上的情况，
  // 不得因为逐行都 ok 就把整体说成「全部正常」。
  if (health.overall === "degraded") return "warning";
  if (health.overall === "error") return "error";
  return "ok";
}

/**
 * 机读渠道 key → 展示标签。与后端 `payloads.CHANNEL_LABELS` 逐项一致
 * （2026-12-15 P2-1 约定）：后端正常会同时下发 `sender_identity`（完整中文
 * 标签），这里用于「只有 channel 没有 sender_identity」的旧响应兜底。
 */
const CHANNEL_IDENTITY_LABELS: Record<string, string> = {
  wecom_mcp: "企业微信·本人身份（MCP）",
  wecom_personal: "企业微信·本人身份",
  wecom_app: "企业微信·应用",
  aibot: "企业微信·机器人",
  aibot_proactive: "企业微信·机器人",
  feishu_user: "飞书·本人身份",
  feishu_app: "飞书·机器人/应用",
  dingtalk_user: "钉钉·本人身份",
  dingtalk_bot: "钉钉·机器人",
};

/** 未知/新渠道 key 的关键词兜底；注意先判 app，避免 wecom_app 被当作机器人。 */
const channelIdentityKind = (channel: string): string => {
  const code = channel.trim().toLowerCase();
  if (!code) return "";
  if (code.includes("mcp")) return "本人身份（MCP）";
  if (code.includes("aibot")) return "机器人";
  if (code.includes("app")) return "应用";
  if (code.includes("bridge") || code.includes("personal")) return "本人身份";
  if (code.includes("dws")) return "本人身份";
  if (code.includes("bot")) return "机器人";
  if (code.includes("user") || code.includes("identity")) return "本人身份";
  return "";
};

/**
 * 出站消息的渠道身份标签。后端 `message_payload` 下发的 `sender_identity`
 * （或兼容的 `channel_label`）已是完整展示文案时直接使用；只有机读 `channel`
 * 时先查与后端一致的精确映射表，未命中再按关键词推导；都缺失（历史消息、
 * 旧后端）时安全降级为「身份未知」。
 */
export function outboundIdentityLabel(
  message: Pick<Message, "platform" | "sender_identity" | "channel_label" | "channel">,
): string {
  const explicit = (message.sender_identity || message.channel_label || "").trim();
  if (explicit) return explicit;
  const channel = (message.channel || "").trim().toLowerCase();
  const exact = CHANNEL_IDENTITY_LABELS[channel];
  if (exact) return exact;
  const kind = channelIdentityKind(channel);
  if (kind) return `${platformMetaOf(message.platform).label}·${kind}`;
  return "身份未知";
}

/**
 * Safe lookup for platforms that arrive from the backend rather than from this
 * module's own constant list. A row carrying an unknown platform string (a
 * newer server, a legacy record) must render as a neutral badge instead of
 * throwing and white-screening the page — `platformMeta[x].color` on an unknown
 * key is a TypeError inside render.
 */
export function platformMetaOf(platform: string | null | undefined) {
  const known = platform ? platformMeta[platform as Platform] : undefined;
  return (
    known ?? {
      label: platform ? String(platform) : "未知平台",
      color: "#94a3b8",
      soft: "#f1f5f9",
      short: "?",
    }
  );
}

/**
 * Per-platform upload ceiling, kept in sync with each adapter's
 * `MAX_FILE_BYTES`. Validating in the UI with a larger number promises an
 * upload the backend will then reject after the user has already sent it.
 *
 * Backend reference: feishu.py 30MB, dingtalk.py 20MB, wecom.py 20MB.
 */
export const platformMaxFileMb: Record<Platform, number> = {
  feishu: 30,
  dingtalk: 20,
  wecom: 20,
};

export const statusMeta: Record<TaskStatus, { label: string; tone: string }> = {
  open: { label: "待处理", tone: "open" },
  in_progress: { label: "进行中", tone: "progress" },
  done: { label: "已完成", tone: "done" },
};

export const syncMeta: Record<string, { label: string; tone: string }> = {
  synced: { label: "已同步", tone: "ok" },
  local: { label: "仅本地", tone: "muted" },
  pending: { label: "同步中", tone: "warn" },
  partial: { label: "部分同步", tone: "warn" },
  failed: { label: "同步失败", tone: "danger" },
};

export function cn(...values: Array<string | false | null | undefined>): string {
  return values.filter(Boolean).join(" ");
}

export function initials(name: string): string {
  if (!name) return "?";
  const trimmed = name.trim();
  if (/^[A-Za-z]/.test(trimmed)) {
    const parts = trimmed.split(/\s+/);
    return (parts[0][0] + (parts[1]?.[0] || "")).toUpperCase();
  }
  // 中文（及其它非拉丁文字）取前两个字符：「管理员」→「管理」。
  // 旧实现用 slice(-2)，三字中文名会只剩后两字（「管理员」→「理员」）。
  return Array.from(trimmed).slice(0, 2).join("") || "?";
}

export function avatarTone(name: string): string {
  const tones = ["blue", "violet", "teal", "amber", "rose", "slate"];
  let sum = 0;
  for (const char of name) sum += char.charCodeAt(0);
  return tones[sum % tones.length];
}

export function formatTime(value: string | null | undefined): string {
  if (!value) return "--";
  const date = new Date(value);
  const now = new Date();
  const sameDay = date.toDateString() === now.toDateString();
  return new Intl.DateTimeFormat("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    ...(sameDay ? {} : { month: "2-digit", day: "2-digit" }),
  }).format(date);
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "--";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

export function formatDateLabel(value: string): string {
  const date = new Date(value);
  const today = new Date();
  const yesterday = new Date();
  yesterday.setDate(today.getDate() - 1);
  if (date.toDateString() === today.toDateString()) return "今天";
  if (date.toDateString() === yesterday.toDateString()) return "昨天";
  return new Intl.DateTimeFormat("zh-CN", { month: "long", day: "numeric", weekday: "short" }).format(date);
}

export function formatBytes(bytes: number): string {
  if (!bytes) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  return `${(bytes / 1024 ** index).toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

export function isImage(mime: string): boolean {
  return mime.startsWith("image/");
}

export function isPdf(mime: string): boolean {
  return mime === "application/pdf";
}

export function isText(mime: string): boolean {
  return mime.startsWith("text/") || mime === "application/json";
}

export function clipText(text: string, max = 80): string {
  const clean = text.replace(/\s+/g, " ").trim();
  return clean.length > max ? `${clean.slice(0, max)}…` : clean;
}

export function conversationId(platform: Platform, chatId: string): string {
  const bytes = new TextEncoder().encode(`${platform}:${chatId}`);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/**
 * 人物展示名。后端在 `users.display_name` 为空时**故意**返回空串（契约 §A.3：
 * 不得伪造名字），所以这里按契约回退到平台句柄，而不是编一个名字。
 */
export function personDisplayName(person: {
  display_name: string;
  identities: { platform: Platform; platform_user_id: string }[];
}): string {
  const name = person.display_name?.trim();
  if (name) return name;
  const identity = person.identities[0];
  if (identity?.platform_user_id) return identity.platform_user_id;
  return "未命名";
}

/** 「提取待办」结果来源的中文标签。source 由后端给出，前端不做推断。 */
export function extractSourceLabel(source: "llm" | "regex"): string {
  return source === "llm" ? "DeepSeek 智能提取" : "本地正则提取";
}

/**
 * 降级原因的人话解释（契约 §C.4 的 9 种失败）。无论哪种降级，结果本身仍然可用，
 * 文案必须说清「这是降级结果」，不能让用户以为用了大模型。
 */
const degradeReasonTexts: Record<string, string> = {
  llm_disabled: "智能提取未启用，已在本地用正则识别",
  llm_not_configured: "未配置 DeepSeek 密钥，已在本地用正则识别",
  llm_timeout: "模型响应超时，已在本地用正则识别",
  llm_http_4xx: "模型接口拒绝请求，已在本地用正则识别",
  llm_http_5xx: "模型服务异常，已在本地用正则识别",
  llm_network_error: "无法连接模型服务，已在本地用正则识别",
  llm_bad_response: "模型返回无法解析，已在本地用正则识别",
  llm_error: "模型调用出错，已在本地用正则识别",
};

export function degradeReasonText(reason: string | null): string | null {
  if (!reason) return null;
  return degradeReasonTexts[reason] || `模型不可用（${reason}），已在本地用正则识别`;
}

/**
 * 置信度视觉分级。低置信度必须显眼提示，避免用户把草稿当成确定结果提交。
 * 阈值与契约 §C.5 的正则置信度（0.4 / 0.5 / 0.6）对齐。
 */
export function confidenceMeta(confidence: number): { tone: "high" | "medium" | "low"; label: string } {
  if (confidence >= 0.75) return { tone: "high", label: "置信度较高" };
  if (confidence >= 0.5) return { tone: "medium", label: "置信度中等" };
  return { tone: "low", label: "置信度偏低" };
}

/* ------------------------------------------------------------------ 待办截止提醒 */

/**
 * 「提前提醒」可选项。`null` 表示不提醒（提交时显式传 null，后端就不会落 remind_at）。
 * 默认值是 30 分钟（用户需求：设截止时间时默认提前 30 分钟提醒）。
 */
export const REMIND_OPTIONS: Array<{ value: number | null; label: string }> = [
  { value: null, label: "不提醒" },
  { value: 5, label: "提前 5 分钟" },
  { value: 30, label: "提前 30 分钟" },
  { value: 60, label: "提前 1 小时" },
  { value: 1440, label: "提前 1 天" },
];

/** 默认提前量（分钟）。 */
export const DEFAULT_REMIND_BEFORE_MINUTES = 30;

/** 把提前量翻成中文，供横幅/详情复用；未知值回退成「提前 N 分钟」。 */
export function remindOptionLabel(minutes: number | null | undefined): string {
  if (minutes === null || minutes === undefined) return "不提醒";
  const known = REMIND_OPTIONS.find((option) => option.value === minutes);
  if (known) return known.label;
  if (minutes % 1440 === 0) return `提前 ${minutes / 1440} 天`;
  if (minutes % 60 === 0) return `提前 ${minutes / 60} 小时`;
  return `提前 ${minutes} 分钟`;
}

/**
 * 到期状态的人话表述。分钟数由后端算好（`minutes_until_due` 负数=已逾期），
 * 前端不再做时区换算，避免服务器 UTC 与浏览器本地时区打架。
 */
export function dueStatusText(
  minutesUntilDue: number | null,
  isOverdue: boolean,
  overdueMinutes: number,
): string {
  if (isOverdue) {
    const minutes = Math.max(overdueMinutes, 0);
    if (minutes < 60) return `已逾期 ${minutes} 分钟`;
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    return `已逾期 ${hours} 小时${rest ? ` ${rest} 分钟` : ""}`;
  }
  if (minutesUntilDue === null) return "已到提醒时间";
  if (minutesUntilDue <= 0) return "即将到期";
  if (minutesUntilDue < 60) return `还有 ${minutesUntilDue} 分钟`;
  const hours = Math.floor(minutesUntilDue / 60);
  const rest = minutesUntilDue % 60;
  return `还有 ${hours} 小时${rest ? ` ${rest} 分钟` : ""}`;
}

