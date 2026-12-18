import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, QrCode, RefreshCw, Smartphone, X } from "lucide-react";
import { ApiError, api } from "../api";
import { cn, platformMetaOf } from "../utils";
import {
  QrCountdown,
  QrStateChip,
  describeApiError,
  qrImageSrc,
  useCountdown,
  type QrPhase,
} from "./QrLoginShared";

/**
 * 流程 B：「一个二维码登录 dws」。
 *
 * dws 自己**从不**渲染二维码（官方单测反向断言输出不得含方块字符，二进制里
 * `(*QRCode).ToSmallString` 计数为 0 —— 见 docs/DINGTALK_DUAL_QR_CONTRACT.md §2.2），
 * 所以二维码由**后端**生成 SVG，前端只负责显示 + 轮询 + 状态呈现。
 *
 * 硬约束：
 * - `flow_id` 是不透明句柄，**不是** dws 的 flowId 原值；前端不解析、不记录它。
 * - 二维码 SVG 内含设备流完整 URL（`callerUmt` / `user_code`）：必须显示给用户扫，
 *   但**不得**写入 localStorage / sessionStorage / console / URL query。这里只用
 *   `<img src="data:…">` 渲染，不做任何持久化与日志。
 * - 轮询间隔**不得小于**后端下发的 `poll_interval`（后端 2s 起、上限 30s）。
 * - 轮询总时长硬上限 10 分钟；到点即过期，不无限轮询。
 * - `scanned` 只在后端真的返回时才显示（dws 无独立「已扫码」态），**不得伪造**。
 * - 取消/卸载时必须调 `/cancel`，避免后端留下孤儿 `dws auth login` 进程（SEC-7）。
 * - 成功后核对后端返回的 `profile`：必须是 `corpId:userId` 全形式，且其 userId 必须
 *   等于当前 Relay 账号绑定的钉钉 `platform_user_id`。不一致 = 授权到的不是本人，
 *   明确报失败，**不假装成功**。
 */

const MAX_POLL_SECONDS = 600;
const DEFAULT_POLL_SECONDS = 2;
const MIN_POLL_SECONDS = 2;
const MAX_POLL_INTERVAL_SECONDS = 30;

function clampPollInterval(value: unknown): number {
  const seconds = typeof value === "number" && Number.isFinite(value) ? value : DEFAULT_POLL_SECONDS;
  return Math.min(MAX_POLL_INTERVAL_SECONDS, Math.max(MIN_POLL_SECONDS, Math.round(seconds)));
}

function clampExpiry(value: unknown): number {
  const seconds = typeof value === "number" && Number.isFinite(value) ? value : MAX_POLL_SECONDS;
  return Math.max(1, Math.min(MAX_POLL_SECONDS, Math.floor(seconds)));
}

/** `corpId:userId` 全形式 → userId；格式不对返回 null（不得猜）。 */
function profileUserId(profile: string | null | undefined): string | null {
  if (typeof profile !== "string") return null;
  const trimmed = profile.trim();
  const separator = trimmed.lastIndexOf(":");
  if (separator <= 0 || separator === trimmed.length - 1) return null;
  return trimmed.slice(separator + 1);
}

/** 流程 token 用自增计数而不是 `Date.now()`：同毫秒内两次发起也不会撞号。 */
let dwsFlowSeq = 0;

/** 组件实例编号：模块级「当前活跃流程」用它区分「自己」与「另一个实例」。 */
let dwsInstanceSeq = 0;

/**
 * 模块级「当前活跃流程」标记。
 *
 * 正常布局下本组件只有一个实例（设置页），但同屏两个实例时两边会各起一个后端 flow、
 * 各轮询一次；后端对同一用户只允许一个进行中的 flow（第二个 `start` 返回 409），
 * 所以先启动的那个必须让位——**并且要通知后端终止它**，否则会留下孤儿
 * `dws auth login` 进程（契约 SEC-7）。
 *
 * 这是健壮性加固（当前布局下不会触发），不是可复现缺陷。
 */
let activeDwsFlow: { owner: number; reset: (reason: string) => void } | null = null;

export function DwsAuthQr({
  expectedUserId,
  onCompleted,
}: {
  /** 当前 Relay 账号绑定的钉钉 userId（`me.accounts[dingtalk].platform_user_id`）。 */
  expectedUserId: string | null;
  onCompleted: () => void | Promise<void>;
}) {
  const platform = platformMetaOf("dingtalk");
  const [instanceId] = useState(() => ++dwsInstanceSeq);
  const [phase, setPhase] = useState<QrPhase>("idle");
  const [detail, setDetail] = useState("");
  const [qrSrc, setQrSrc] = useState<string | null>(null);
  const [profile, setProfile] = useState<string | null>(null);
  /** 授权成功但后端反查不到 profile：只能提示刷新核对，不引导重新授权。 */
  const [profileUnconfirmed, setProfileUnconfirmed] = useState(false);
  const [deadline, setDeadline] = useState<number | null>(null);
  const [pollSeconds, setPollSeconds] = useState(DEFAULT_POLL_SECONDS);
  const remaining = useCountdown(deadline, phase === "pending" || phase === "scanned");

  const flowRef = useRef<{ token: number; flowId: string } | null>(null);
  const startTokenRef = useRef(0);
  const inFlightRef = useRef(false);
  const expectedUserIdRef = useRef(expectedUserId);
  const onCompletedRef = useRef(onCompleted);
  useEffect(() => {
    expectedUserIdRef.current = expectedUserId;
  }, [expectedUserId]);
  useEffect(() => {
    onCompletedRef.current = onCompleted;
  }, [onCompleted]);

  const stopFlow = useCallback(() => {
    flowRef.current = null;
    if (activeDwsFlow?.owner === instanceId) activeDwsFlow = null;
    setDeadline(null);
    setQrSrc(null);
  }, [instanceId]);

  /**
   * 让位给另一个实例：回到 idle、收掉二维码，并**通知后端终止**自己那个 flow，
   * 否则会留下孤儿 `dws auth login` 进程。
   */
  const resetSelf = useCallback(
    (reason: string) => {
      const flow = flowRef.current;
      stopFlow();
      setPhase("idle");
      setDetail(reason);
      if (flow) void api.dwsAuthCancel(flow.flowId).catch(() => undefined);
    },
    [stopFlow],
  );

  const start = useCallback(async () => {
    const token = ++dwsFlowSeq;
    startTokenRef.current = token;
    // 模块级只允许一个活跃流程：同屏另一个实例若还挂着二维码，先让它收掉并终止后端 flow。
    const existing = activeDwsFlow;
    if (existing && existing.owner !== instanceId) {
      existing.reset("另一个 dws 授权入口已启动，这里的二维码已收起。");
    }
    // 上一次流程若还在等授权，必须先让后端终止它，否则会留下孤儿进程。
    // 顺序要紧：先 stopFlow()（它会释放自己名下的模块级标记），**再**登记自己为活跃，
    // 否则刚登记的标记会被紧接着的 stopFlow() 清掉，同屏互斥就失效了。
    const previous = flowRef.current;
    stopFlow();
    activeDwsFlow = { owner: instanceId, reset: resetSelf };
    setPhase("starting");
    setDetail("");
    setProfile(null);
    setProfileUnconfirmed(false);
    if (previous) void api.dwsAuthCancel(previous.flowId).catch(() => undefined);
    try {
      const data = await api.dwsAuthStart();
      if (startTokenRef.current !== token) return;
      const src = qrImageSrc(data?.qr_svg);
      if (!data?.flow_id || !src) {
        throw new Error("后端没有返回可用的二维码（flow_id / qr_svg 缺失或格式不对）。");
      }
      flowRef.current = { token, flowId: data.flow_id };
      setQrSrc(src);
      setPollSeconds(clampPollInterval(data.poll_interval));
      setDeadline(Date.now() + clampExpiry(data.expires_in) * 1000);
      setPhase("pending");
      setDetail("");
    } catch (error) {
      if (startTokenRef.current !== token) return;
      stopFlow();
      setPhase("failed");
      setDetail(describeApiError(error, "获取 dws 授权二维码失败，请重试。"));
    }
  }, [instanceId, resetSelf, stopFlow]);

  const cancel = useCallback(async () => {
    const flow = flowRef.current;
    stopFlow();
    setPhase("idle");
    setDetail("已取消 dws 授权。");
    if (!flow) return;
    try {
      await api.dwsAuthCancel(flow.flowId);
    } catch (error) {
      // 取消失败不能吞掉：用户需要知道后端可能还留着进程。
      setDetail(describeApiError(error, "取消请求失败，后端可能仍在等待授权，请稍后重试。"));
    }
  }, [stopFlow]);

  const pollOnce = useCallback(
    async (token: number) => {
      const flow = flowRef.current;
      if (!flow || flow.token !== token || inFlightRef.current) return;
      inFlightRef.current = true;
      try {
        const status = await api.dwsAuthStatus(flow.flowId);
        if (flowRef.current?.token !== token) return;
        const state = typeof status?.state === "string" ? status.state : "";
        if (state === "pending" || state === "scanned") {
          setPhase(state);
          if (typeof status.poll_interval === "number") {
            setPollSeconds(clampPollInterval(status.poll_interval));
          }
          if (typeof status.expires_in === "number") {
            setDeadline(Date.now() + clampExpiry(status.expires_in) * 1000);
          }
          setDetail(status.detail || "");
          return;
        }
        if (state === "success") {
          stopFlow();
          const granted = status.profile ?? null;
          const grantedUserId = profileUserId(granted);
          const expected = expectedUserIdRef.current;
          if (granted === null) {
            // dws 进程以 exit 0 结束 = 授权**确实成功**；后端只是没能反查这次登录
            // 对应哪个 profile（`_resolve_profile_after_login` 在快照缺失、零候选、
            // 多候选时一律返回 None，不猜）。这时不能显示「失败」——那会骗用户去
            // 重新授权；也不能说「已核对」——没人核对过。给「刷新」动作。
            setProfile(null);
            setProfileUnconfirmed(true);
            setPhase("success");
            setDetail("dws 已授权成功，但后端未能确认授权到的 profile，请刷新页面核对后再使用。");
            await onCompletedRef.current();
            return;
          }
          setProfileUnconfirmed(false);
          if (!grantedUserId) {
            setPhase("failed");
            setDetail(
              `后端返回的 profile「${granted}」不是 corpId:userId 全形式，无法确认授权到的是本人，请重新授权。`,
            );
            return;
          }
          if (expected && grantedUserId !== expected) {
            setPhase("failed");
            setDetail(
              `授权到的 dws 身份（${granted}）与当前账号绑定的${platform.label}身份（${expected}）不是同一个人，` +
                "已拒绝按本人身份使用。请重新授权。",
            );
            return;
          }
          setPhase("success");
          setProfile(granted);
          // 没有可比对的本人身份时**不能**说「已核对」：明确告诉用户还差一步。
          setDetail(
            expected
              ? `授权成功：${granted}`
              : `授权成功：${granted}。但当前账号还没有绑定${platform.label}身份，无法核对授权到的是否本人；` +
                `请先完成上方的「扫码登录${platform.label}账号」。`,
          );
          await onCompletedRef.current();
          return;
        }
        if (state === "expired") {
          stopFlow();
          setPhase("expired");
          setDetail(status.detail || "授权码已过期，请重新获取。");
          return;
        }
        if (state === "failed") {
          stopFlow();
          setPhase("failed");
          setDetail(status.detail || "dws 授权失败，请重新获取二维码。");
          return;
        }
        // 未知状态一律失败关闭：宁可报错，也不要让用户对着一个不动的二维码。
        stopFlow();
        setPhase("failed");
        setDetail(status?.detail || `后端返回了未知状态：${state || "(空)"}`);
      } catch (error) {
        if (flowRef.current?.token !== token) return;
        const message = describeApiError(error, "查询授权状态失败，请重新获取二维码。");
        // 404 = flow 已不存在（被取消或已结束）；401 = Relay 登录失效。两者都不可恢复。
        if (error instanceof ApiError && (error.status === 404 || error.status === 401)) {
          stopFlow();
          setPhase("failed");
          setDetail(message);
          return;
        }
        // 其余按瞬时网络错误处理：保留二维码继续轮询，但把错误摆出来，不静默。
        setDetail(message);
      } finally {
        inFlightRef.current = false;
      }
    },
    [platform.label, stopFlow],
  );

  useEffect(() => {
    const flow = flowRef.current;
    if (!flow || (phase !== "pending" && phase !== "scanned")) return;
    const token = flow.token;
    const timer = window.setInterval(() => {
      void pollOnce(token);
    }, pollSeconds * 1000);
    return () => window.clearInterval(timer);
  }, [phase, pollSeconds, pollOnce]);

  // 倒计时归零 = 超过轮询总时长上限（或 dws 报 EXPIRED）→ 明确过期，不无限等。
  // 判定直接比本机时间戳，不依赖倒计时 state（它只用于显示）。
  useEffect(() => {
    if ((phase !== "pending" && phase !== "scanned") || deadline === null) return;
    if (Date.now() < deadline) return;
    const flow = flowRef.current;
    stopFlow();
    setPhase("expired");
    setDetail("授权码已过期，请重新获取。");
    if (flow) void api.dwsAuthCancel(flow.flowId).catch(() => undefined);
  }, [phase, deadline, remaining, stopFlow]);

  // 卸载时取消进行中的 flow，避免后端留下孤儿进程。
  useEffect(
    () => () => {
      const flow = flowRef.current;
      flowRef.current = null;
      if (activeDwsFlow?.owner === instanceId) activeDwsFlow = null;
      if (flow) void api.dwsAuthCancel(flow.flowId).catch(() => undefined);
    },
    [instanceId],
  );

  const busy = phase === "starting";
  const showQr = (phase === "pending" || phase === "scanned") && qrSrc !== null;

  return (
    <section className="qr-panel" aria-label="扫码授权 dws">
      <header className="qr-panel-head">
        <div>
          <h3>扫码授权 dws</h3>
          <p>用{platform.label} App 扫码授权本机 dws，之后才能以你本人的身份收发{platform.label}消息。</p>
        </div>
        <QrStateChip phase={phase} />
      </header>

      <div className="qr-panel-body">
        {showQr && (
          <div className="qr-frame">
            <img className="qr-image" src={qrSrc ?? undefined} alt="dws 授权二维码" />
          </div>
        )}

        {phase === "idle" && (
          <button className="button primary" onClick={() => void start()} disabled={busy}>
            <QrCode size={15} /> 获取 dws 授权二维码
          </button>
        )}

        {phase === "starting" && (
          <p className="qr-note">
            <Loader2 size={14} className="spin" /> 正在获取二维码…
          </p>
        )}

        {(phase === "pending" || phase === "scanned") && (
          <>
            <p className="qr-note">
              <Smartphone size={14} /> 请用{platform.label} App 扫描上方二维码完成授权。
            </p>
            <QrCountdown seconds={remaining} />
            <button className="button ghost small" onClick={() => void cancel()}>
              <X size={13} /> 取消
            </button>
          </>
        )}

        {(phase === "expired" || phase === "failed") && (
          <button className="button primary" onClick={() => void start()}>
            <RefreshCw size={15} /> 重新获取二维码
          </button>
        )}

        {phase === "success" && profile && <p className="qr-profile">当前 dws 身份：{profile}</p>}

        {phase === "success" && profileUnconfirmed && (
          <button
            className="button primary"
            onClick={() => window.location.reload()}
            title="重新读取后端会话，确认这次授权对应哪个 dws 身份"
          >
            <RefreshCw size={15} /> 刷新页面核对
          </button>
        )}

        {phase === "success" && !profileUnconfirmed && (
          <button className="button ghost small" onClick={() => void start()}>
            <RefreshCw size={13} /> 重新授权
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

        {phase === "idle" && !detail && (
          <p className="qr-hint">
            授权按参数维度确认：之后每次发到新的会话，可能还需要你在{platform.label}里再确认一次。
          </p>
        )}
      </div>

      <footer className="qr-panel-foot">
        <p className="qr-hint">
          二维码由后端生成，内含一次性设备授权链接，只在本页内存里显示；
          关闭或取消后会通知后端终止等待，不会留下后台进程。
        </p>
      </footer>
    </section>
  );
}
