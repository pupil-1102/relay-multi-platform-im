import { useNavigate, useSearchParams, Navigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowRight,
  Building2,
  CheckCircle2,
  Info,
  Loader2,
  LogIn,
  MessageSquare,
  ShieldCheck,
  UserPlus,
  Zap,
} from "lucide-react";
import { api } from "../api";
import { useAuth } from "../AuthContext";
import type { Platform } from "../types";
import { platformMeta } from "../utils";
import { useToast } from "../Toast";
import { useState } from "react";
import { DingTalkAccountQr } from "../components/DingTalkAccountQr";

const platformCopy: Record<Platform, { title: string; subtitle: string }> = {
  feishu: { title: "飞书", subtitle: "任务 v2 · 引用回复 · 任务事件" },
  dingtalk: { title: "钉钉", subtitle: "Stream · 待办事件 · 群引用" },
  wecom: { title: "企业微信", subtitle: "智能机器人 · 待办状态 · H5 创建" },
};

type Mode = "login" | "register";

export function Login() {
  const { me, loginDemo, loginWithPassword, registerAccount, refresh } = useAuth();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [mode, setMode] = useState<Mode>("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [formBusy, setFormBusy] = useState(false);
  const [demoBusy, setDemoBusy] = useState(false);
  const [formError, setFormError] = useState("");

  /**
   * 扫码登录成功后的收尾。
   *
   * 后端 `qr-callback` 会自己 `set_session_cookie`：这可能是**首次登录**（会话刚建立），
   * 也可能是已登录用户多绑一个身份。这里统一按「普通登录成功」处理——刷新 `me` 后
   * 由 `AuthProvider` 驱动跳转，不假设一定是在给已登录账号加绑。
   */
  const onQrCompleted = async () => {
    await refresh();
    await queryClient.invalidateQueries({ queryKey: ["auth-config"] });
    navigate("/", { replace: true });
  };

  const config = useQuery({ queryKey: ["auth-config"], queryFn: api.authConfig });

  if (me) {
    return <Navigate to="/" replace />;
  }

  const authError = params.get("auth_error");
  const allowRegistration = config.data?.allow_registration !== false;
  const isRegister = mode === "register";

  const submit = async () => {
    const mail = email.trim();
    if (!mail || !mail.includes("@")) {
      setFormError("请输入有效的邮箱地址");
      return;
    }
    if (!password) {
      setFormError("请输入密码");
      return;
    }
    if (isRegister && password.length < 8) {
      setFormError("密码至少需要 8 位");
      return;
    }
    setFormError("");
    setFormBusy(true);
    try {
      if (isRegister) {
        await registerAccount(mail, password, displayName);
        toast.push("账号已创建，欢迎使用 Relay", "success");
      } else {
        await loginWithPassword(mail, password);
      }
      navigate("/", { replace: true });
    } catch (error) {
      const message = error instanceof Error ? error.message : "操作失败";
      setFormError(message);
    } finally {
      setFormBusy(false);
    }
  };

  const demo = async () => {
    setDemoBusy(true);
    try {
      await loginDemo();
      navigate("/", { replace: true });
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "登录失败", "error");
    } finally {
      setDemoBusy(false);
    }
  };

  return (
    <div className="login-page">
      <section className="login-brand">
        <div className="login-brand-top">
          <div className="brand-mark large">R</div>
          <div>
            <div className="brand-name light">Relay</div>
            <div className="brand-sub light">统一消息台</div>
          </div>
        </div>
        <div className="login-hero">
          <p className="eyebrow">ONE INBOX · ONE ACTION LOOP</p>
          <h1>
            三个平台的消息，
            <br />
            一个地方处理完。
          </h1>
          <p className="login-lead">
            接收、阅读、回复、建待办、回写状态。平台差异封装在 Adapter 层，业务闭环只经过一套统一模型。
          </p>
          <ul className="login-points">
            <li>
              <CheckCircle2 size={17} /> 三平台消息实时汇聚，引用回复保留上下文
            </li>
            <li>
              <CheckCircle2 size={17} /> 待办状态双向同步，sync_token 抑制事件回声
            </li>
            <li>
              <CheckCircle2 size={17} /> 消息一键转待办，文件与上下文可回溯
            </li>
          </ul>
        </div>
        <div className="login-brand-foot">
          <span>
            <ShieldCheck size={14} /> 平台凭据仅存于后端
          </span>
          <span>
            <Zap size={14} /> WebSocket 实时推送
          </span>
        </div>
      </section>

      <section className="login-panel">
        <div className="login-card">
          <div className="login-card-head">
            <div className="login-icon">
              {isRegister ? <UserPlus size={21} /> : <Building2 size={21} />}
            </div>
            <div>
              <h2>{isRegister ? "创建账号" : "登录工作台"}</h2>
              <p>{isRegister ? "注册后即可独立收发消息、待办与文件" : "使用邮箱密码，或授权平台账号登录"}</p>
            </div>
          </div>

          {authError && <div className="auth-error">{authError}</div>}

          <div className="login-tabs" role="tablist" aria-label="登录或注册">
            <button
              type="button"
              role="tab"
              aria-selected={!isRegister}
              className={`login-tab ${!isRegister ? "active" : ""}`}
              onClick={() => {
                setMode("login");
                setFormError("");
              }}
            >
              <LogIn size={14} /> 登录
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={isRegister}
              className={`login-tab ${isRegister ? "active" : ""}`}
              onClick={() => {
                if (!allowRegistration) {
                  toast.push("当前部署已关闭注册，请联系管理员", "info");
                  return;
                }
                setMode("register");
                setFormError("");
              }}
              disabled={!allowRegistration}
            >
              <UserPlus size={14} /> 注册
            </button>
          </div>

          <form
            className="login-form"
            onSubmit={(event) => {
              event.preventDefault();
              void submit();
            }}
          >
            <label className="field">
              <span>邮箱</span>
              <input
                type="email"
                autoComplete="email"
                value={email}
                onChange={(event) => setEmail(event.target.value)}
                placeholder="you@example.com"
                aria-label="邮箱"
              />
            </label>
            {isRegister && (
              <label className="field">
                <span>显示名称（可选）</span>
                <input
                  value={displayName}
                  onChange={(event) => setDisplayName(event.target.value)}
                  placeholder="你的姓名"
                  autoComplete="nickname"
                  aria-label="显示名称"
                />
              </label>
            )}
            <label className="field">
              <span>密码</span>
              <input
                type="password"
                autoComplete={isRegister ? "new-password" : "current-password"}
                value={password}
                onChange={(event) => setPassword(event.target.value)}
                placeholder={isRegister ? "至少 8 位" : "输入密码"}
                aria-label="密码"
              />
            </label>
            {formError && <p className="login-form-error">{formError}</p>}
            {!isRegister && !allowRegistration && config.data?.demo_login && (
              // In self-registration-off deployments the operator can choose
              // to publish the reviewer account from .env. Nothing is
              // hard-coded in the repository.
              <div className="login-demo-card">
                <div className="login-demo-head">
                  <Info size={14} />
                  <span>评审演示账号</span>
                </div>
                <div className="login-demo-row">
                  <span>邮箱</span>
                  <code>{config.data.demo_login.email}</code>
                </div>
                <div className="login-demo-row">
                  <span>密码</span>
                  <code>{config.data.demo_login.password}</code>
                </div>
                <p className="login-demo-note">
                  该账号已绑定飞书 / 钉钉 / 企业微信三个平台身份，可直接体验收发消息。为保护演示环境，账号处于受限评审演示模式：可浏览、收发消息并创建待办，平台配置、解绑身份与删除等操作受限制。
                </p>
              </div>
            )}
            <button className="button primary wide" type="submit" disabled={formBusy}>
              {formBusy ? (
                <Loader2 size={16} className="spin" />
              ) : isRegister ? (
                <UserPlus size={16} />
              ) : (
                <LogIn size={16} />
              )}
              {isRegister ? "创建账号" : "登录"}
            </button>
            {!allowRegistration && (
              <p className="login-hint">
                当前部署已关闭自助注册，请使用上方评审演示账号登录。
              </p>
            )}
          </form>

          <div className="login-divider">
            <span>或使用平台账号</span>
          </div>

          <div className="login-platforms">
            {(Object.keys(platformMeta) as Platform[]).map((platform) => {
              const configured = config.data?.configured?.[platform];
              return (
                <a
                  key={platform}
                  className={`login-platform ${configured ? "" : "disabled"}`}
                  href={`/api/auth/${platform}/start`}
                  onClick={(event) => {
                    if (!configured) {
                      event.preventDefault();
                      toast.push(`${platformMeta[platform].label} OAuth 尚未配置，请先填写环境变量`, "info");
                    }
                  }}
                >
                  <span className="login-platform-dot" style={{ background: platformMeta[platform].color }} />
                  <span className="login-platform-main">
                    <strong>{platformCopy[platform].title}</strong>
                    <span>{platformCopy[platform].subtitle}</span>
                  </span>
                  <span className="login-platform-state">
                    {configured ? "OAuth 登录" : "未配置"}
                    <ArrowRight size={14} />
                  </span>
                </a>
              );
            })}
          </div>

          {/*
            钉钉账号扫码登录：不要求先登录 Relay（后端 qr-start/qr-callback 无门槛，
            见 t2 契约 §2.1 修订），所以它必须出现在登录页——它本身就是首次登录入口。
            dws 授权入口**不在这里**：那三个端点必须已登录（能改本机 dws profile），
            只在「平台配置」页提供。
          */}
          <div className="login-divider">
            <span>或扫码登录</span>
          </div>
          <div className="login-qr">
            <DingTalkAccountQr
              configured={config.data?.configured?.dingtalk === true}
              onCompleted={onQrCompleted}
            />
          </div>

          {config.data?.dev_login && (
            <>
              <div className="login-divider">
                <span>或</span>
              </div>
              <button className="button ghost wide" onClick={() => void demo()} disabled={demoBusy}>
                {demoBusy ? <Loader2 size={16} className="spin" /> : <MessageSquare size={16} />}
                {config.data?.demo_mode ? "进入演示工作台" : "本地试运行登录"}
              </button>
            </>
          )}

          <p className="login-note">
            {config.data?.demo_mode
              ? "演示模式使用 mock 平台适配器，全部闭环能力可操作、可验收；真实平台凭据配置后可切换。"
              : "三个平台身份已绑定到演示账号，登录后即可查看并回复真实消息。"}
          </p>
        </div>

        <div className="login-meta">
          <span>Relay 1.0</span>
          <span>FastAPI · React · SQLite</span>
          <span>多平台工作台</span>
        </div>
      </section>
    </div>
  );
}
