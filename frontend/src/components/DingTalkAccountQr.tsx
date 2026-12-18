import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, QrCode, RefreshCw, Smartphone, X } from "lucide-react";
import { api } from "../api";
import type { Account } from "../types";
import { cn, platformMetaOf } from "../utils";
import {
  QrCountdown,
  QrStateChip,
  describeApiError,
  originMismatchHint,
  sameOriginAs,
  useCountdown,
  type QrPhase,
} from "./QrLoginShared";

/**
 * 流程 A：钉钉账号扫码登录 Relay（钉钉 → Relay）。
 *
 * 官方 SDK `window.DTFrameLogin` 把二维码渲染在 `login.dingtalk.com` 的 iframe 里，
 * 结果由它向**桌面父窗口** postMessage 回来（见 docs/DINGTALK_DUAL_QR_CONTRACT.md §2.1，
 * 证据 `.tmp/dingtalk-qr-research/ddlogin_pretty.txt`）。Relay 不自己生成这个二维码。
 *
 * 安全与状态机约束：
 * - `authCode` / OAuth `state` 是凭据：只走 POST body，**不**进 URL query、
 *   localStorage / sessionStorage / console（契约 SEC-3）。本文件不做任何持久化、不打日志。
 * - **同源硬约束**（官方文档原文）：嵌码页面必须与 `redirect_uri` 同源，否则扫码后
 *   没有任何反应。Vite dev server（5173）下必然不同源 → 这里拿到后端下发的
 *   `redirect_uri` 后**先比对再渲染二维码**，不同源就明确报错，绝不让用户对着一个
 *   永远不动的二维码（契约 B-6）。
 * - `scanned`（已扫码待确认）在本 SDK 下**不可观测** → 只渲染 `pending`，不伪造。
 * - 过期 = OAuth state 超 10 分钟（后端 `consume_oauth_state`）或本地倒计时归零。
 * - 成功后**再取一次 `/api/auth/me` 核对**：`me` 里的钉钉身份必须与换票响应一致，
 *   否则明确报「会话与后端不一致」，不假装成功。
 */

interface DTFrameLoginOptions {
  client_id: string;
  redirect_uri: string;
  response_type: string;
  scope: string;
  prompt?: string;
  state?: string;
}

interface DTFrameLoginResult {
  redirectUrl?: string;
  authCode?: string;
  state?: string;
}

declare global {
  interface Window {
    DTFrameLogin?: (
      element: { id: string; width?: number; height?: number },
      options: DTFrameLoginOptions,
      onSuccess: (result: DTFrameLoginResult) => void,
      onError: (message: string) => void,
    ) => void;
  }
}

/** 官方扫码 SDK，版本锁死（契约 §2.1 的证据即取自 0.21.0）。 */
const SDK_URL = "https://g.alicdn.com/dingding/h5-dingtalk-login/0.21.0/ddlogin.js";

/** OAuth state 的有效期：后端 `consume_oauth_state` 固定 10 分钟。 */
const QR_STATE_TTL_SECONDS = 600;

const QR_SIZE = 300;

/** 每次流程一个唯一容器 id：SDK 要求按 id 找元素，且 id 必须能被 getElementById 命中。 */
let embedSeq = 0;

/** 流程 token 用自增计数而不是 `Date.now()`：同毫秒内两次发起也不会撞号。 */
let accountFlowSeq = 0;

/** 组件实例编号：模块级「当前活跃流程」用它区分「自己」与「另一个实例」。 */
let accountInstanceSeq = 0;

/**
 * 模块级「当前活跃流程」标记。
 *
 * 官方 SDK 每次调用 `DTFrameLogin` 都会在 **window** 上注册一个 `message` 监听且
 * **从不移除**（`ddlogin.js` 源码里没有移除接口），所以同屏两个实例各拿一个二维码时，
 * 同一条 postMessage 会被两边各处理一次，页面上也会叠两层 iframe。登录页与设置页各挂
 * 一个本组件实例，正常不会同时存在；一旦同屏出现，先启动的那个必须让位——它的 iframe
 * 由它自己清掉，不留活动 frame。
 *
 * 这是健壮性加固（当前布局下不会触发），不是可复现缺陷。
 */
let activeAccountFlow: { owner: number; reset: (reason: string) => void } | null = null;

let sdkPromise: Promise<void> | null = null;

/** 加载官方 SDK；失败必须抛错（不能静默留一块空白）。 */
function loadDingTalkSdk(): Promise<void> {
  if (typeof window !== "undefined" && window.DTFrameLogin) return Promise.resolve();
  if (sdkPromise) return sdkPromise;
  sdkPromise = new Promise<void>((resolve, reject) => {
    const script = document.createElement("script");
    script.src = SDK_URL;
    script.async = true;
    script.onload = () => {
      if (window.DTFrameLogin) {
        resolve();
        return;
      }
      sdkPromise = null;
      reject(new Error("扫码组件已下载，但没有提供 DTFrameLogin 接口。"));
    };
    script.onerror = () => {
      sdkPromise = null;
      script.remove();
      reject(new Error("二维码组件加载失败：无法下载官方扫码脚本，请检查网络后重试。"));
    };
    document.head.appendChild(script);
  });
  return sdkPromise;
}

function dingtalkAccount(accounts: Account[] | undefined): Account | null {
  return (accounts || []).find((account) => account.platform === "dingtalk") ?? null;
}

export function DingTalkAccountQr({
  configured,
  onCompleted,
}: {
  /** 后端下发的 `configured.dingtalk`；未配置时按钮置灰并说明原因，不去撞一个必失败的接口。 */
  configured: boolean;
  onCompleted: () => void | Promise<void>;
}) {
  const platform = platformMetaOf("dingtalk");
  const [containerId] = useState(() => `dingtalk-qr-embed-${++embedSeq}`);
  const [instanceId] = useState(() => ++accountInstanceSeq);
  const [phase, setPhase] = useState<QrPhase>("idle");
  const [detail, setDetail] = useState("");
  const [deadline, setDeadline] = useState<number | null>(null);
  const remaining = useCountdown(deadline, phase === "pending");
  // SDK 每次调用都会永久注册一个 message 监听且从不移除，所以每次流程带一个 token，
  // 回调里先核对「是不是当前这一次流程」，旧流程的回调一律丢弃。
  const flowRef = useRef<{ token: number; handled: boolean; state: string } | null>(null);
  // 最近一次 start() 的 token：flowRef 被清空后仍可判断「有没有更新的流程接管」。
  const latestTokenRef = useRef(0);
  const onCompletedRef = useRef(onCompleted);
  useEffect(() => {
    onCompletedRef.current = onCompleted;
  }, [onCompleted]);

  const clearEmbed = useCallback(() => {
    const container = document.getElementById(containerId);
    if (container) container.innerHTML = "";
  }, [containerId]);

  const releaseActive = useCallback(() => {
    if (activeAccountFlow?.owner === instanceId) activeAccountFlow = null;
  }, [instanceId]);

  /**
   * 终结一次流程的**唯一**出口：撤掉 iframe、释放流程句柄与模块级标记。
   *
   * SDK 的 `message` 监听无法移除（官方 `ddlogin.js` 没有提供移除接口），所以能做的
   * 是让页面不再持有活动的第三方 frame：成功与失败都必须走这里，否则「换一个账号」
   * 每点一次就在 DOM 里叠一层隐藏 iframe。
   */
  const finish = useCallback(
    (next: QrPhase, message: string) => {
      clearEmbed();
      flowRef.current = null;
      releaseActive();
      setDeadline(null);
      setPhase(next);
      setDetail(message);
    },
    [clearEmbed, releaseActive],
  );

  /** 让位给另一个实例：回到 idle 并收掉自己的 iframe。 */
  const resetSelf = useCallback(
    (reason: string) => {
      finish("idle", reason);
    },
    [finish],
  );

  const submitAuthCode = useCallback(
    async (token: number, result: DTFrameLoginResult) => {
      const flow = flowRef.current;
      if (!flow || flow.token !== token || flow.handled) return;
      flow.handled = true;
      const code = result?.authCode;
      if (!code) {
        finish("failed", "扫码结果里没有 authCode，无法完成登录，请重新获取二维码。");
        return;
      }
      if (result.state && result.state !== flow.state) {
        // state 不匹配 = 这次回调不属于本次流程，失败关闭（不拿别人的码去换票）。
        finish("failed", "扫码返回的 state 与本次登录不一致，已拒绝换票，请重新获取二维码。");
        return;
      }
      setPhase("submitting");
      try {
        const payload = await api.dingtalkQrCallback({ auth_code: code, state: flow.state });
        if (flowRef.current?.token !== token) return;
        const bound = dingtalkAccount(payload?.accounts);
        setDeadline(null);
        setPhase("success");
        setDetail(
          bound
            ? `登录成功：${platform.label}身份 ${bound.display_name || "（未命名）"}（${bound.platform_user_id}）。`
            : `登录成功，但后端返回的账号列表里没有${platform.label}身份，请刷新页面确认。`,
        );
        // **先**回读后端会话核对：前端看到的身份必须就是后端给的那一个。
        // 放在 onCompleted 之前——登录页在会话建立后会立刻跳走，组件随之卸载，
        // 放到后面这次核对就永远不会执行。
        try {
          const fresh = await api.me();
          if (flowRef.current?.token !== token) return;
          const freshAccount = dingtalkAccount(fresh?.accounts);
          if (!freshAccount || (bound && freshAccount.platform_user_id !== bound.platform_user_id)) {
            finish("failed", "登录后前端会话与后端返回的账号不一致，请刷新页面后重试。");
            return;
          }
        } catch (error) {
          if (flowRef.current?.token !== token) return;
          finish(
            "failed",
            `登录已成功，但核对账号信息失败：${describeApiError(
              error,
              "请手动刷新页面。",
              "登录已成功，但当前会话读不回来，请刷新页面后重试。",
            )}`,
          );
          return;
        }
        // 核对全部通过后才清理：撤掉 iframe、释放流程句柄与模块级标记。
        // 刻意**不**提前——上面的 token 核对依赖 `flowRef.current`，提前清空会让
        // 「会话与后端不一致」这条失败分支永远不触发。
        clearEmbed();
        flowRef.current = null;
        releaseActive();
        // 核对通过后再让上层刷新 `me`（会话 cookie 由后端 set_session_cookie 写入）。
        // 首次登录时上层据此建立会话并跳转；已登录时则只是多绑一个身份。
        try {
          await onCompletedRef.current();
        } catch (error) {
          // 流程已终结（flowRef 为空）；若期间已有更新的流程接管，不覆盖它的画面。
          if (latestTokenRef.current !== token) return;
          setPhase("failed");
          setDetail(
            `登录已成功，但刷新页面状态失败：${describeApiError(error, "请手动刷新页面。")}`,
          );
        }
      } catch (error) {
        if (flowRef.current?.token !== token) return;
        const message = describeApiError(
          error,
          "提交登录失败，请重新获取二维码。",
          "登录服务拒绝了这次请求（401），请重新获取二维码再试。",
        );
        // 后端 `consume_oauth_state` 抛的是「OAuth state 已过期」；归到过期态，给重新获取按钮。
        finish(message.includes("过期") ? "expired" : "failed", message);
      }
    },
    [finish, platform.label],
  );

  const start = useCallback(async () => {
    const token = ++accountFlowSeq;
    const requestedAt = Date.now();
    // 模块级只允许一个活跃流程：同屏另一个实例若还挂着二维码，先让它收掉。
    const existing = activeAccountFlow;
    if (existing && existing.owner !== instanceId) {
      existing.reset("另一个扫码入口已启动，这里的二维码已收起。");
    }
    activeAccountFlow = { owner: instanceId, reset: resetSelf };
    flowRef.current = { token, handled: false, state: "" };
    latestTokenRef.current = token;
    setPhase("starting");
    setDetail("");
    setDeadline(null);
    clearEmbed();
    try {
      const data = await api.dingtalkQrStart();
      if (flowRef.current?.token !== token) return;
      if (!data?.state || !data?.redirect_uri || !data?.client_id) {
        throw new Error("后端没有返回完整的扫码参数（state / redirect_uri / client_id）。");
      }
      if (!sameOriginAs(data.redirect_uri)) {
        finish("failed", originMismatchHint(data.redirect_uri));
        return;
      }
      await loadDingTalkSdk();
      if (flowRef.current?.token !== token) return;
      const login = window.DTFrameLogin;
      if (!login) throw new Error("扫码组件不可用（DTFrameLogin 未加载）。");
      flowRef.current.state = data.state;
      login(
        { id: containerId, width: QR_SIZE, height: QR_SIZE },
        {
          client_id: data.client_id,
          redirect_uri: data.redirect_uri,
          response_type: data.response_type || "code",
          scope: data.scope || "openid",
          prompt: data.prompt || "consent",
          state: data.state,
        },
        (result) => {
          void submitAuthCode(token, result);
        },
        (message) => {
          const flow = flowRef.current;
          if (!flow || flow.token !== token || flow.handled) return;
          flow.handled = true;
          finish("failed", message || "扫码失败，请重新获取二维码。");
        },
      );
      // SDK 可能同步报错（Element not found / Missing parameters / Browser not support）：
      // finish() 已把 flowRef 置空，这里自然 return。
      const flow = flowRef.current;
      if (!flow || flow.token !== token || flow.handled) return;
      // 从**发起请求**的时刻起算：state 由后端在这次请求里创建，本地截止时间只会
      // 早于或等于后端过期时间，绝不会出现「本地说还有效、后端已拒绝」。
      setDeadline(requestedAt + QR_STATE_TTL_SECONDS * 1000);
      setPhase("pending");
    } catch (error) {
      if (flowRef.current?.token !== token) return;
      finish("failed", describeApiError(error, "获取二维码失败，请重试。"));
    }
  }, [clearEmbed, containerId, finish, instanceId, resetSelf, submitAuthCode]);

  const cancel = useCallback(() => {
    finish("idle", "已取消扫码登录。");
  }, [finish]);

  // 倒计时归零 = OAuth state 已过 10 分钟，扫码必然失败 → 明确进入过期态。
  // 判定直接比本机时间戳，不依赖倒计时 state（它只用于显示）。
  useEffect(() => {
    if (phase !== "pending" || deadline === null) return;
    if (Date.now() < deadline) return;
    finish("expired", "二维码已过期，请重新获取。");
  }, [phase, deadline, remaining, finish]);

  useEffect(
    () => () => {
      flowRef.current = null;
      clearEmbed();
      releaseActive();
    },
    [clearEmbed, releaseActive],
  );

  const showQr = phase === "pending";
  const busy = phase === "starting" || phase === "submitting";

  return (
    <section className="qr-panel" aria-label={`扫码登录${platform.label}账号`}>
      <header className="qr-panel-head">
        <div>
          <h3>扫码登录{platform.label}账号</h3>
          <p>用{platform.label} App 扫码，以你本人的{platform.label}身份登录 Relay。</p>
        </div>
        <QrStateChip phase={phase} />
      </header>

      <div className="qr-panel-body">
        {/* SDK 需要一个真实存在的元素来挂 iframe；非 pending 时用 CSS 隐藏。 */}
        <div className={cn("qr-frame", showQr ? "" : "is-hidden")}>
          <div id={containerId} className="qr-embed" />
        </div>

        {phase === "idle" && (
          <button
            className="button primary"
            onClick={() => void start()}
            disabled={busy || !configured}
            title={configured ? undefined : `${platform.label} OAuth 尚未配置`}
          >
            <QrCode size={15} /> 扫码登录{platform.label}账号
          </button>
        )}

        {!configured && phase === "idle" && (
          <p className="qr-detail error" role="alert">
            {platform.label} OAuth 尚未配置（缺少应用凭据），请联系管理员在「平台配置」里填写并保存。
          </p>
        )}

        {phase === "starting" && (
          <p className="qr-note">
            <Loader2 size={14} className="spin" /> 正在获取二维码…
          </p>
        )}

        {phase === "pending" && (
          <>
            <p className="qr-note">
              <Smartphone size={14} /> 请用{platform.label} App 扫描上方二维码，并在手机上确认登录。
            </p>
            <QrCountdown seconds={remaining} />
            <button className="button ghost small" onClick={cancel}>
              <X size={13} /> 取消
            </button>
          </>
        )}

        {phase === "submitting" && (
          <p className="qr-note">
            <Loader2 size={14} className="spin" /> 正在提交登录…
          </p>
        )}

        {(phase === "expired" || phase === "failed") && (
          <button className="button primary" onClick={() => void start()}>
            <RefreshCw size={15} /> 重新获取二维码
          </button>
        )}

        {phase === "success" && (
          <button className="button ghost small" onClick={() => void start()}>
            <RefreshCw size={13} /> 换一个{platform.label}账号
          </button>
        )}

        {detail && (
          <p
            className={cn(
              "qr-detail",
              phase === "failed" || phase === "expired" ? "error" : phase === "success" ? "ok" : "",
            )}
            role={phase === "failed" || phase === "expired" ? "alert" : undefined}
          >
            {detail}
          </p>
        )}

        {phase === "idle" && !detail && configured && (
          <p className="qr-hint">
            扫码后会把你自己的{platform.label}会话接进来，之后收发消息都以这个身份进行。
          </p>
        )}
      </div>

      <footer className="qr-panel-foot">
        <p className="qr-hint">
          {platform.label}要求「嵌码页面」与回调地址同源。用 Vite 开发服务器（5173）打开本页时扫码不会有反应，
          请改用后端地址打开；确实不同源时，点上面的按钮会直接报错而不是给你一块空白。
        </p>
      </footer>
    </section>
  );
}
