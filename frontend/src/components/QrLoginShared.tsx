import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Clock, Loader2, QrCode, ScanLine } from "lucide-react";
import { ApiError } from "../api";
import { cn } from "../utils";

/**
 * 两个扫码登录入口（钉钉账号 / dws 授权）共用的展示零件。
 *
 * 设计约束（docs/DINGTALK_DUAL_QR_CONTRACT.md §2.1 A.2 / §2.2 B.3）：
 * - 状态只有五态：待扫码 / 已扫码 / 成功 / 过期 / 失败，外加「未开始」与两个进行中态。
 * - **`scanned`（已扫码待确认）只在后端真的返回该信号时才渲染**。钉钉官方 SDK
 *   （`DTFrameLogin`）不提供这个信号，dws 的状态机也只有
 *   PENDING/APPROVED/REJECTED/EXPIRED/CANCELLED —— 前端**不得用定时器伪造**。
 *   这里的 `scanned` 只是「后端若返回就能正确显示」，两条流程都不会自己进入它。
 * - 敏感字段（device URL / user_code / flowId / authCode / OAuth state）**不得**写入
 *   localStorage / sessionStorage / console / URL query：本文件与两个面板都不做任何
 *   持久化，也不打日志，倒计时只存在于 React 内存态。
 */

export type QrPhase =
  | "idle"
  | "starting"
  | "pending"
  | "scanned"
  | "submitting"
  | "success"
  | "expired"
  | "failed";

const STATE_META: Record<QrPhase, { label: string; tone: string }> = {
  idle: { label: "未开始", tone: "idle" },
  starting: { label: "正在获取二维码", tone: "busy" },
  pending: { label: "待扫码", tone: "pending" },
  scanned: { label: "已扫码，待确认", tone: "scanned" },
  submitting: { label: "正在提交", tone: "busy" },
  success: { label: "成功", tone: "ok" },
  expired: { label: "已过期", tone: "warning" },
  failed: { label: "失败", tone: "error" },
};

/** 状态徽标。五态文案固定，便于验收时逐态核对。 */
export function QrStateChip({ phase }: { phase: QrPhase }) {
  const meta = STATE_META[phase];
  return (
    <span className={cn("qr-state", meta.tone)} role="status" aria-live="polite">
      {meta.tone === "busy" ? (
        <Loader2 size={12} className="spin" />
      ) : meta.tone === "ok" ? (
        <CheckCircle2 size={12} />
      ) : meta.tone === "warning" || meta.tone === "error" ? (
        <AlertTriangle size={12} />
      ) : meta.tone === "scanned" ? (
        <ScanLine size={12} />
      ) : (
        <QrCode size={12} />
      )}
      {meta.label}
    </span>
  );
}

/** 倒计时文案。秒数由调用方给出，这里不做任何时区换算。 */
export function formatCountdown(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(safe / 60);
  const rest = safe % 60;
  return `${String(minutes).padStart(2, "0")}:${String(rest).padStart(2, "0")}`;
}

/**
 * 剩余秒数 = deadline − 本机当前时间，**每次渲染现算**。
 *
 * 刻意不用「把算出的秒数（或 `now`）存进 state」：
 * - 存秒数：deadline 刚被赋值的那个渲染里 state 还是上一次流程遗留的 0，调用方的
 *   「归零即过期」effect 会在同一轮 commit 读到 0 而误判过期（实测：dws 面板一拿到
 *   二维码就跳「已过期」）。
 * - 存 `now`：长时间空闲后首次渲染用的是过期时间戳，剩余时间会被**高估**。
 * 这里只在 state 里放一个「每秒 +1 的 tick」用来触发重渲染，数值本身永远是现算的。
 * 过期判定同样由调用方直接比 `Date.now()`，不依赖这个展示值。
 */
export function useCountdown(deadline: number | null, active: boolean): number {
  const [, setTick] = useState(0);

  useEffect(() => {
    if (deadline === null || !active) return;
    const timer = window.setInterval(() => setTick((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [deadline, active]);

  if (deadline === null) return 0;
  return Math.max(0, Math.ceil((deadline - Date.now()) / 1000));
}

export function QrCountdown({ seconds }: { seconds: number }) {
  return (
    <span className="qr-countdown">
      <Clock size={12} /> 有效期剩余 {formatCountdown(seconds)}
    </span>
  );
}

/** 把任何异常翻成一句可展示的话，绝不静默吞掉。 */
export function describeApiError(
  error: unknown,
  fallback: string,
  unauthorizedMessage?: string,
): string {
  if (error instanceof ApiError) {
    if (error.status === 401) {
      return unauthorizedMessage || error.message || "登录已失效，请先重新登录 Relay 后再试。";
    }
    if (error.status === 409) return error.message || "已有进行中的授权流程，请稍后再试。";
    return error.message || fallback;
  }
  if (error instanceof Error && error.message) return error.message;
  if (typeof error === "string" && error) return error;
  return fallback;
}

/** 只取 origin；解析失败一律当作「不同源」，宁可报错也不要给一块永远不动的二维码。 */
export function sameOriginAs(url: string): boolean {
  try {
    return new URL(url, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

/** 同源失败时的提示。只复述后端下发的回调 origin，前端不拼任何地址。 */
export function originMismatchHint(redirectUri: string): string {
  let target = redirectUri;
  try {
    target = new URL(redirectUri, window.location.href).origin;
  } catch {
    /* 原样展示后端下发的值 */
  }
  return (
    `当前页面（${window.location.origin}）与钉钉回调地址（${target}）不同源，` +
    "扫码后不会有任何反应。请改用与回调同源的地址打开本页（例如后端自带的 8000 端口），" +
    "不要用 Vite 开发服务器的 5173 端口。"
  );
}

/**
 * 后端下发的 SVG 原文 → `<img src>` 用的 data URI。
 *
 * 用 `<img>` 而不是 `dangerouslySetInnerHTML`：SVG 作为图片加载时浏览器**不会执行**
 * 其中的脚本或事件处理器，即使后端返回了意外内容也不会变成 XSS。
 * 设备流 URL（含 callerUmt / user_code）因此只会出现在 DOM 内存里，
 * 不进 storage、不进地址栏、不进 console。
 */
export function qrImageSrc(svg: unknown): string | null {
  if (typeof svg !== "string") return null;
  const trimmed = svg.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("data:image/svg+xml")) return trimmed;
  if (!/<svg[\s>]/i.test(trimmed)) return null;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(trimmed)}`;
}
