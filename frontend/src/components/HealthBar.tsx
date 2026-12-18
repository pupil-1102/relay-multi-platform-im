import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronUp,
  ClipboardCopy,
  ExternalLink,
  Loader2,
  QrCode,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
} from "lucide-react";
import { api } from "../api";
import { useToast } from "../Toast";
import type { PlatformHealthItem } from "../types";
import {
  HEALTH_TOKEN_WARN_SECONDS,
  cn,
  healthAttentionEntries,
  healthOverallTone,
  healthPlatformEntries,
  platformHealthTone,
  platformMeta,
} from "../utils";

/**
 * 顶部常驻通道健康条（B）。
 *
 * 设计约束（见 docs/INNOVATION_ABC_CONTRACT.md §B）：
 * - 新端点 `/api/platforms/health`，不扩展现有 `/api/platforms/status`。
 * - 平台名一律走 `platformMeta`，不硬编码；`platforms` 的三个键由后端保证存在，
 *   但前端仍按「有多少渲染多少」处理，绝不因为少一个键而崩溃。
 * - `remediation.command` 由后端下发，前端只负责复制，**不拼任何 dws 路径**。
 * - 轮询 30 秒；接口失败时降级成「状态未知」，不报错、不白屏。
 */

/** 轮询间隔（毫秒）。契约要求不得小于 30 秒，避免打爆后端探针。 */
const POLL_INTERVAL_MS = 30_000;

/**
 * 令牌预警阈值（毫秒）。与后端 `_EXPIRING_SOON_SECONDS` 保持同一口径（30 分钟），
 * 具体判定逻辑抽到 `utils.platformHealthTone`，侧栏与健康条共用，避免互相矛盾。
 */
const TOKEN_WARN_SECONDS = HEALTH_TOKEN_WARN_SECONDS;

type Tone = "ok" | "warning" | "error" | "unknown";

const toneColor: Record<Tone, string> = {
  ok: "#16a34a",
  warning: "#d97706",
  error: "#e11d48",
  unknown: "#94a3b8",
};

function relativeMinutes(seconds: number): string {
  const abs = Math.abs(seconds);
  if (abs < 60) return "不足 1 分钟";
  const minutes = Math.round(abs / 60);
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.round(minutes / 60);
  return `${hours} 小时`;
}

/** 令牌剩余时间的人话表述；null 表示后端也不知道（token_expires_at 为 NULL）。 */
function tokenRemainingText(seconds: number | null): string | null {
  if (seconds === null) return null;
  if (seconds < 0) return `令牌已过期 ${relativeMinutes(seconds)}`;
  return `令牌剩余 ${relativeMinutes(seconds)}`;
}

/** 单个平台的展示色调。判定逻辑与侧栏共用（见 utils.platformHealthTone）。 */
function platformTone(item: PlatformHealthItem): Tone {
  return platformHealthTone(item);
}

/** 后端 reason code 的中文人话；未知 code 原样显示，不吞掉。 */
const reasonLabels: Record<string, string> = {
  user_token_expired: "用户授权已过期",
  token_expiring_soon: "令牌即将过期",
  dws_not_logged_in: "dws 未登录",
  dws_error: "dws 不可用",
  dws_unknown: "dws 登录态未知",
  dws_owner_profile_missing: "部分账号未绑定钉钉身份，无法订阅个人待办事件",
  dws_owner_unavailable: "部分账号因 dws 连接数上限未建立连接",
  dws_owner_error: "部分账号的 dws 待办事件连接出错",
  dws_owner_reconnecting: "部分账号的 dws 待办事件连接正在重连",
  channel_error: "通道报错",
  channel_reconnecting: "通道正在重连",
  channel_starting: "通道正在启动",
  account_missing: "当前账号未绑定该平台身份",
  feishu_api_quota_exhausted: "飞书本月 API 调用额度已用尽",
  feishu_mirror_budget_paused: "飞书个人会话同步已达月度调用预算，已暂停",
  probe_failed: "健康检查失败",
};

/** 后端 reasons 是「机读 code + 中文数量说明」混合数组；code 形如全小写蛇形。 */
const isReasonCode = (value: string): boolean => /^[a-z][a-z0-9_]*$/.test(value);

/**
 * 逐条列出该平台「待处理」的具体原因：后端 reasons 里的 code 映射为中文，
 * 后端附带的中文数量说明按文案去重后并入；再加前端按令牌剩余时间提前升级
 * 出的原因（与 platformTone 同源）。这样「N 项待处理」点开后不会只看到
 * 「正常」，也不会把同一句中文显示两遍。
 */
function attentionReasons(item: PlatformHealthItem): string[] {
  const labels: string[] = [];
  const add = (label: string) => {
    if (label && !labels.includes(label)) labels.push(label);
  };
  const expiresIn = item.account?.expires_in_seconds;
  const tokenTooClose =
    typeof expiresIn === "number" && expiresIn <= TOKEN_WARN_SECONDS;
  const tokenDetail =
    typeof expiresIn === "number"
      ? expiresIn < 0
        ? `令牌已过期（${relativeMinutes(expiresIn)}前）`
        : `令牌即将过期（剩余 ${relativeMinutes(expiresIn)}）`
      : "";
  const humanTexts = (item.reasons || []).filter((reason) => !isReasonCode(reason));
  // 后端为 dws_owner_* 另附「N 个账号…」的中文数量说明；有它时不再重复通用的
  // code 中文标签，避免同一件事说两遍（无中文说明时才退回通用标签）。
  const hasOwnerCountText = humanTexts.some((text) => text.includes("个账号"));
  for (const reason of item.reasons || []) {
    if (!isReasonCode(reason)) {
      // 后端塞进 reasons 的中文数量说明（如「2 个账号未绑定钉钉身份…」）：
      // 原样保留一次，不重复渲染。
      add(reason);
      continue;
    }
    if (reason.startsWith("dws_owner_") && hasOwnerCountText) continue;
    if (reason === "token_expiring_soon" && tokenDetail) {
      // 把「将过期」展开成剩余时间，明细里能直接看到还剩多久。
      add(tokenDetail);
      continue;
    }
    add(reasonLabels[reason] || reason);
  }
  if (tokenTooClose && !labels.some((label) => label.includes("令牌"))) {
    add(tokenDetail);
  }
  if (item.account?.needs_reauth && !labels.some((label) => label.includes("重新授权") || label.includes("授权已过期"))) {
    add("需要重新授权");
  }
  return labels;
}

function overallLabelForTone(tone: Tone, backendOverall: string): string {
  if (backendOverall === "unknown" || tone === "unknown") return "状态未知";
  if (tone === "error") return "有通道异常";
  if (tone === "warning") return "有通道需要关注";
  return "全部正常";
}

/** 复制到剪贴板：优先 Clipboard API，失败时退回 execCommand，保证旧浏览器/非安全上下文也能用。 */
async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* 落到下面的兜底 */
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-1000px";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const copied = document.execCommand("copy");
    document.body.removeChild(area);
    return copied;
  } catch {
    return false;
  }
}

/** 平台中文名来自 platformMeta；未知键直接回退到键名，绝不猜测。 */
function platformLabel(platform: string): string {
  return platformMeta[platform as keyof typeof platformMeta]?.label || platform;
}

export function HealthBar() {
  const toast = useToast();
  const [expanded, setExpanded] = useState(false);

  const health = useQuery({
    queryKey: ["platform-health"],
    queryFn: api.platformHealth,
    // 契约 §B.0：不得小于 30 秒，避免每次轮询都惊动后端探针。
    refetchInterval: POLL_INTERVAL_MS,
    refetchIntervalInBackground: false,
    retry: 1,
    // 健康条是常驻装饰件，接口失败时保留上一次成功的画面，避免闪烁。
    placeholderData: (previous) => previous,
  });

  const copyRemediation = async (platform: string, command: string | null) => {
    if (!command) {
      toast.push(`${platformLabel(platform)} 没有可直接复制的修复命令，请查看详情`, "info");
      return;
    }
    const copied = await copyToClipboard(command);
    if (copied) {
      toast.push(`已复制 ${platformLabel(platform)} 修复命令：${command}`, "success");
    } else {
      toast.push(`复制失败，请手动复制：${command}`, "error");
    }
  };

  // ---------------------------------------------------------------- 降级：接口失败
  if (health.isError || (!health.data && health.isLoading)) {
    const failed = health.isError;
    return (
      <div className="health-bar unknown" role="status" aria-live="polite">
        <div className="health-bar-main">
          <span className="health-overall">
            <span className="health-dot" style={{ background: toneColor.unknown }} />
            {failed ? "状态未知" : "正在检测通道…"}
          </span>
          <span className="health-note">
            {failed ? "健康预检接口暂时不可用，不影响消息收发" : "首次检测中"}
          </span>
        </div>
        <button
          className="health-refresh"
          onClick={() => void health.refetch()}
          title="重新检测"
          disabled={health.isFetching}
        >
          {health.isFetching ? <Loader2 size={12} className="spin" /> : <RefreshCw size={12} />}
          重试
        </button>
      </div>
    );
  }

  if (!health.data) {
    return (
      <div className="health-bar unknown" role="status" aria-live="polite">
        <div className="health-bar-main">
          <span className="health-overall">
            <span className="health-dot" style={{ background: toneColor.unknown }} />
            状态未知
          </span>
        </div>
      </div>
    );
  }

  const data = health.data;
  const entries = healthPlatformEntries(data);
  // 以各平台实际展示色调的最严重项作为整体色调：前端对「≤30 分钟」的提前
  // 升级也会反映到 overall 上，不再出现「全部正常」与「N 项待处理」并存。
  const tone = healthOverallTone(data);
  // 后端探针失败兜底（overall=unknown）：三行都只是「未知」，既不是正常也不是
  // 待处理，不计入「N 项待处理」，避免把未知说成问题。
  const healthUnknown = data.overall === "unknown" || tone === "unknown";
  const attention = healthUnknown ? [] : healthAttentionEntries(data);
  const needsLogin = entries.filter(
    ([, item]) => item.reasons?.includes("user_token_expired") || item.account?.needs_reauth,
  );
  // dws 未登录时浏览器用户无法在服务器上敲命令：唯一的修复入口是「平台配置」页的
  // dws 扫码授权面板，所以这里给的是站内跳转，不是可复制的终端命令。
  const dwsNeedsScan = entries.filter(([, item]) =>
    item.reasons?.includes("dws_not_logged_in"),
  );

  return (
    <div className={cn("health-bar", tone)} role="status" aria-live="polite">
      <div className="health-bar-main">
        <span className="health-overall">
          {tone === "ok" ? (
            <ShieldCheck size={13} />
          ) : tone === "unknown" ? (
            <AlertTriangle size={13} />
          ) : (
            <ShieldAlert size={13} />
          )}
          <span className="health-dot" style={{ background: toneColor[tone] }} />
          {overallLabelForTone(tone, data.overall)}
        </span>

        <div className="health-platforms">
          {entries.map(([platform, item]) => {
            const itemTone = platformTone(item);
            const remaining = tokenRemainingText(item.account?.expires_in_seconds ?? null);
            const label = platformLabel(platform);
            return (
              <span
                className={cn("health-platform", itemTone)}
                key={platform}
                title={
                  item.channel_detail
                    ? `${label}：${item.channel_detail}`
                    : `${label}：${item.channel}`
                }
              >
                <span className="health-dot" style={{ background: toneColor[itemTone] }} />
                <span className="health-platform-name">{label}</span>
                {remaining && <span className="health-token">{remaining}</span>}
                {item.account === null && item.channel === "disabled" && (
                  <span className="health-token">未启用</span>
                )}
              </span>
            );
          })}
        </div>

        {needsLogin.map(([platform, item]) => {
          // 用户授权过期 → 走平台 OAuth 重新登录，这在浏览器里直接可用。
          // 只有拿不到 OAuth 入口（例如纯 dws 场景）才退回复制命令。
          const authUrl = item.remediation?.url;
          if (authUrl) {
            return (
              <a
                className="health-relogin"
                key={`relogin-${platform}`}
                href={authUrl}
                title={item.remediation?.message || "重新登录该平台账号"}
              >
                <ExternalLink size={11} />
                {platformLabel(platform)}重新登录
              </a>
            );
          }
          return (
            <button
              className="health-relogin"
              key={`relogin-${platform}`}
              onClick={() => void copyRemediation(platform, item.remediation?.command ?? null)}
              title={item.remediation?.message || "复制修复命令"}
            >
              <ClipboardCopy size={11} />
              {platformLabel(platform)}重新登录
            </button>
          );
        })}

        {dwsNeedsScan.map(([platform]) => (
          <Link
            className="health-relogin"
            key={`dws-scan-${platform}`}
            to="/settings#dws-scan"
            title="dws 授权已失效，去「平台配置」扫码重新授权"
          >
            <QrCode size={11} />
            {platformLabel(platform)}扫码重新授权
          </Link>
        ))}

        {entries.length > 0 && (
          <button
            className="health-toggle"
            onClick={() => setExpanded((value) => !value)}
            aria-expanded={expanded}
            title={expanded ? "收起详情" : "查看详情"}
          >
            {attention.length > 0 ? `${attention.length} 项待处理` : "详情"}
            {expanded ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
          </button>
        )}
      </div>

      {expanded && (
        <div className="health-details">
          {entries.map(([platform, item]) => {
            const itemTone = platformTone(item);
            const command = item.remediation?.command ?? null;
            const url = item.remediation?.url ?? null;
            // dws 未登录时浏览器用户唯一能做的修复是扫码；终端命令只对服务器
            // 管理员有意义，不该成为这一行的主操作。
            const dwsExpired = item.reasons?.includes("dws_not_logged_in") === true;
            // 逐条列出该平台待处理的具体原因（令牌即将过期、通道重连…），
            // 让「N 项待处理」在明细里能找到对应的行与原因。
            const reasons = attentionReasons(item);
            const isAttention = itemTone === "warning" || itemTone === "error";
            const isUnknown = itemTone === "unknown";
            return (
              <div className="health-detail-row" key={`detail-${platform}`}>
                <span className="health-detail-head">
                  <span className="health-dot" style={{ background: toneColor[itemTone] }} />
                  <strong>{platformLabel(platform)}</strong>
                </span>
                <span className="health-detail-message">
                  {isAttention
                    ? reasons.length > 0
                      ? reasons.join("；")
                      : item.remediation?.message || item.channel_detail || "需要关注"
                    : isUnknown
                      ? item.channel_detail || item.remediation?.message || "状态未知"
                      : item.remediation?.message || item.channel_detail || "无详细信息"}
                </span>
                {/* 只列机读 code；中文数量说明已在上面 message 列，避免同一句显示两遍。 */}
                {item.reasons.some(isReasonCode) && (
                  <span
                    className="health-reasons"
                    title={reasons.join(" · ")}
                  >
                    {(item.reasons || []).filter(isReasonCode).join(" · ")}
                  </span>
                )}
                <span className="health-detail-actions">
                  {dwsExpired ? (
                    <Link className="text-button" to="/settings#dws-scan" title="去平台配置页扫码授权">
                      <QrCode size={11} /> 去扫码授权
                    </Link>
                  ) : (
                    <>
                      {command && (
                        <button
                          className="text-button"
                          onClick={() => void copyRemediation(platform, command)}
                          title={command}
                        >
                          <ClipboardCopy size={11} /> 复制命令
                        </button>
                      )}
                      {url && (
                        <a className="text-button" href={url} title={url}>
                          <ExternalLink size={11} /> 打开授权页
                        </a>
                      )}
                    </>
                  )}
                  {!command && !url && itemTone === "ok" && (
                    <span className="health-ok-mark">
                      <Check size={11} /> 正常
                    </span>
                  )}
                  {itemTone === "unknown" && (
                    <span className="health-ok-mark" style={{ color: toneColor.unknown }}>
                      <AlertTriangle size={11} /> 未知
                    </span>
                  )}
                  {(itemTone === "warning" || itemTone === "error") && (
                    <span className="health-ok-mark" style={{ color: toneColor[itemTone] }}>
                      <AlertTriangle size={11} /> 待处理
                    </span>
                  )}
                </span>
              </div>
            );
          })}
          <div className="health-footnote">
            {`每 ${Math.round(POLL_INTERVAL_MS / 1000)} 秒自动复检`}
          </div>
        </div>
      )}
    </div>
  );
}
