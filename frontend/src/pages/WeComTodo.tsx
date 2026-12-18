import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Building2,
  Check,
  ClipboardCopy,
  ClipboardList,
  ExternalLink,
  Info,
  Loader2,
  Smartphone,
} from "lucide-react";
import { api } from "../api";
import { useToast } from "../Toast";
import { PlatformBadge, EmptyState } from "../components/Primitives";

declare global {
  interface Window {
    ww?: any;
    wx?: any;
  }
}

/** 任务 id 是 32 位 hex（见 backend models.new_id）；其它形态一律视为非法参数。 */
const TASK_ID_PATTERN = /^[A-Za-z0-9_-]{8,64}$/;

/**
 * 解析 `?task_id=`：
 * - 缺失 / 空串 / 纯空白 → "";
 * - 形态明显非法（含空格、脚本字符、超长等）→ "";
 * 返回空串时页面进入「缺参可操作状态」，而不是把非法值带进后续请求。
 */
function parseTaskId(raw: string | null): string {
  const value = (raw || "").trim();
  if (!value) return "";
  return TASK_ID_PATTERN.test(value) ? value : "";
}

export function WeComTodoPage() {
  const [params] = useSearchParams();
  const rawTaskId = params.get("task_id");
  const taskId = parseTaskId(rawTaskId);
  const hasInvalidTaskId = Boolean(rawTaskId && rawTaskId.trim() && !taskId);
  const navigate = useNavigate();
  const toast = useToast();
  const [todoId, setTodoId] = useState("");
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState(false);
  const inWeCom = /wxwork/i.test(navigator.userAgent);

  // 缺参时用 toast 告知原因（保留页面上的可操作空态卡片作为主要落点）。
  useEffect(() => {
    if (!taskId) {
      toast.push(
        hasInvalidTaskId
          ? "链接里的 task_id 无效，请从任务详情重新进入"
          : "缺少 task_id，请从任务详情页的「在企微客户端创建」进入",
        "info",
      );
    }
  }, [taskId, hasInvalidTaskId, toast]);

  const copyLink = async () => {
    const text = window.location.href;
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        // http 公网地址不是安全上下文，clipboard API 不可用：退回临时 textarea 复制。
        const area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        const ok = document.execCommand("copy");
        document.body.removeChild(area);
        if (!ok) throw new Error("copy failed");
      }
      toast.push("当前页面链接已复制，可在企业微信内打开", "success");
    } catch {
      toast.push("复制失败，请手动复制地址栏链接", "error");
    }
  };

  const loadScript = (src: string) =>
    new Promise<void>((resolve, reject) => {
      const existing = document.querySelector(`script[src="${src}"]`);
      if (existing) {
        resolve();
        return;
      }
      const script = document.createElement("script");
      script.src = src;
      script.async = true;
      script.onload = () => resolve();
      script.onerror = () => reject(new Error("企微 JS-SDK 加载失败"));
      document.head.appendChild(script);
    });

  const configureSdk = async () => {
    const config = await api.wecomConfig(window.location.href.split("#")[0]);
    if (config.demo || !config.signature || config.signature === "demo") {
      throw new Error("当前是演示模式，未配置企微 JS-SDK 签名");
    }
    await loadScript("https://res.wx.qq.com/open/js/jweixin-1.6.0.js");
    const sdk = window.ww || window.wx;
    if (!sdk) throw new Error("企微 JS-SDK 未注入");
    await new Promise<void>((resolve, reject) => {
      sdk.config({
        debug: false,
        appId: config.corp_id,
        timestamp: config.timestamp,
        nonceStr: config.nonce_str,
        signature: config.signature,
        jsApiList: ["createTodo"],
      });
      sdk.ready(() => resolve());
      sdk.error((error: unknown) => reject(new Error(`JS-SDK 配置失败: ${String(error)}`)));
    });
    return sdk;
  };

  const link = async (id: string) => {
    if (!taskId) {
      toast.push("缺少 task_id，请从任务详情进入", "error");
      return;
    }
    setBusy(true);
    try {
      await api.linkWecom(taskId, id);
      setCreated(true);
      toast.push("企微待办已关联", "success");
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "关联失败", "error");
    } finally {
      setBusy(false);
    }
  };

  const createViaSdk = async () => {
    if (!inWeCom) {
      toast.push("请在企业微信客户端内打开此页面", "info");
      return;
    }
    setBusy(true);
    try {
      const sdk = await configureSdk();
      const result = await new Promise<any>((resolve, reject) => {
        try {
          const maybe = sdk.createTodo({
            content: "来自 Relay 的任务",
            remindTime: "",
            success: resolve,
            fail: reject,
          });
          if (maybe && typeof maybe.then === "function") {
            maybe.then(resolve, reject);
          }
        } catch (error) {
          reject(error);
        }
      });
      const id = result?.todo_id || result?.todoId || result?.id;
      if (!id) throw new Error("JS-SDK 未返回 todo_id");
      await link(id);
    } catch (error) {
      setBusy(false);
      toast.push(error instanceof Error ? error.message : "创建失败", "error");
    }
  };

  // P2-8：缺少/非法 task_id 时给出可操作的空态卡片，而不是一行小字。
  if (!taskId) {
    return (
      <div className="page wecom-page">
        <header className="page-head">
          <div>
            <div className="eyebrow-row">
              <span className="eyebrow">WECOM H5</span>
              <PlatformBadge platform="wecom" compact />
            </div>
            <h1>在企微创建待办</h1>
            <p>这个页面必须从一条待办任务进入，才能把企微待办回传到对应任务。</p>
          </div>
        </header>
        <div className="card wecom-empty-card">
          <EmptyState
            icon={<ClipboardList size={26} />}
            title={hasInvalidTaskId ? "任务参数无效" : "缺少任务参数（task_id）"}
            description={
              hasInvalidTaskId
                ? "链接里的 task_id 格式不正确，可能是复制时被截断。请回到待办页打开目标任务，再点「在企微客户端创建」。"
                : "请先到待办页打开目标任务，在任务详情里点「在企微客户端创建」，系统会带上 task_id 打开本页。"
            }
            action={
              <div className="wecom-empty-actions">
                <button className="button primary" onClick={() => navigate("/tasks")}>
                  <ClipboardList size={15} /> 前往任务列表
                </button>
                <button className="button ghost" onClick={() => navigate("/")}>
                  <ExternalLink size={15} /> 去收件箱找消息
                </button>
              </div>
            }
          />
        </div>
      </div>
    );
  }

  return (
    <div className="page wecom-page">
      <header className="page-head">
        <div>
          <div className="eyebrow-row">
            <span className="eyebrow">WECOM H5</span>
            <PlatformBadge platform="wecom" compact />
          </div>
          <h1>在企微创建待办</h1>
          <p>企业微信服务端没有创建待办接口。请在企微客户端内创建，再把 todo_id 回传到 Relay。</p>
        </div>
      </header>

      <div className="wecom-grid">
        {inWeCom ? (
          <section className="card wecom-card">
            <div className="wecom-card-head">
              <span className="wecom-icon">
                <Smartphone size={20} />
              </span>
              <div>
                <h2>路径 A · 企微客户端 JS-SDK</h2>
                <p>页面需在企微客户端内打开，并完成 JS-SDK 签名。</p>
              </div>
            </div>
            <div className="env-pill online">已检测到企业微信环境</div>
            <button className="button primary" onClick={() => void createViaSdk()} disabled={busy}>
              {busy ? <Loader2 size={15} className="spin" /> : <Building2 size={15} />}
              调用 ww.createTodo 创建
            </button>
            <p className="field-hint">
              真实接入时，后端会通过 <code>/api/wecom/jsapi-config</code> 下发签名；创建成功后自动 POST
              到 <code>/api/tasks/{taskId}/wecom-link</code>。
            </p>
          </section>
        ) : (
          /* P3-4：非企微浏览器里 JS-SDK 根本执行不了，不再把禁用按钮和 SDK 步骤当主操作；
             改为明确提示「请在企微内打开」+ 可复制链接 + 手动回传的替代路径。 */
          <section className="card wecom-card wecom-notice-card">
            <div className="wecom-card-head">
              <span className="wecom-icon alt">
                <Smartphone size={20} />
              </span>
              <div>
                <h2>请在企微客户端内打开</h2>
                <p>当前是普通浏览器，无法调用企微 JS-SDK 自动创建待办。</p>
              </div>
            </div>
            <div className="env-pill">当前不是企业微信环境</div>
            <div className="wecom-notice">
              <Info size={15} />
              <div>
                <strong>怎么做：</strong>
                <p>
                  复制本页链接，粘贴到企业微信的聊天窗口里点开（需在同一账号的企微客户端内）；
                  或者直接在企微里手动创建待办，再把 todo_id 填到右侧「路径 B」回传。
                </p>
              </div>
            </div>
            <div className="wecom-notice-actions">
              <button className="button secondary" onClick={() => void copyLink()}>
                <ClipboardCopy size={15} /> 复制当前链接
              </button>
              <button className="button ghost" onClick={() => navigate("/tasks")}>
                <ClipboardList size={15} /> 返回任务列表
              </button>
            </div>
            <p className="field-hint">
              无需担心：在企微里打开本页后会自动识别环境，并恢复「调用 ww.createTodo 创建」按钮。
            </p>
          </section>
        )}

        <section className="card wecom-card">
          <div className="wecom-card-head">
            <span className="wecom-icon alt">
              <ClipboardCopy size={20} />
            </span>
            <div>
              <h2>路径 B · 手动回传 todo_id</h2>
              <p>适合已在企微客户端创建好待办，或当前在浏览器里操作。</p>
            </div>
          </div>
          <label className="field">
            <span>todo_id</span>
            <input
              value={todoId}
              onChange={(event) => setTodoId(event.target.value)}
              placeholder="例如 17c7d2bd9f20d652840f72f59e796AAA"
            />
          </label>
          <button
            className="button secondary"
            disabled={!todoId.trim() || busy}
            onClick={() => void link(todoId.trim())}
          >
            {busy ? <Loader2 size={15} className="spin" /> : <Check size={15} />}
            关联到任务
          </button>
          <p className="field-hint">
            关联到当前任务 <code>{taskId}</code>；关联成功后可回到任务详情查看平台同步状态。
          </p>
          {created && (
            <button className="button ghost" onClick={() => navigate("/tasks")}>
              返回待办页
            </button>
          )}
        </section>
      </div>
    </div>
  );
}
