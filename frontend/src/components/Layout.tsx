import { useCallback, useEffect, useRef, useState } from "react";
import { NavLink, Navigate, Outlet, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  Bot,
  CheckSquare,
  Files,
  Inbox,
  LogOut,
  Menu,
  Radio,
  Search,
  Settings as SettingsIcon,
  Sparkles,
  Users,
  X,
} from "lucide-react";
import { api } from "../api";
import { useAuth } from "../AuthContext";
import { useToast } from "../Toast";
import { useWebSocket } from "../useWebSocket";
import { cn, healthAttentionEntries, healthPlatformEntries, platformHealthTone, platformMeta } from "../utils";
import { Avatar } from "./Primitives";
import { HealthBar } from "./HealthBar";
import { ReminderBanner } from "./ReminderBanner";

export function Layout() {
  const { me, loading, logout } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const authError = searchParams.get("auth_error");
  const toast = useToast();
  const queryClient = useQueryClient();
  const [connected, setConnected] = useState(false);
  const [mobileNav, setMobileNav] = useState(false);
  const [sidebarQuery, setSidebarQuery] = useState("");
  const searchRef = useRef<HTMLInputElement>(null);

  // The ⌘K hint used to be decoration only. Wire it to focus the search box so
  // the affordance matches reality.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        searchRef.current?.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const onEvent = useCallback(
    (event: { type: string; data: any }) => {
      if (event.type === "message.created") {
        const preview = String(event.data?.text || event.data?.files?.[0]?.filename || "附件消息").slice(0, 36);
        // Backend now scopes events to the owning user, so another account's
        // mirror can no longer push "new message" here. Keep a second line of
        // defence: a message the signed-in user themselves sent (sender_user_id
        // == me) must never be announced as a new incoming message.
        const sentByMe = Boolean(me?.user?.id) && event.data?.sender_user_id === me?.user?.id;
        if (event.data?.direction === "inbound" && !sentByMe) {
          toast.push(`新消息 · ${event.data?.sender_name || "平台用户"}：${preview}`, "info");
        }
        void queryClient.invalidateQueries({ queryKey: ["conversations"] });
        void queryClient.invalidateQueries({ queryKey: ["conversation-messages"] });
        void queryClient.invalidateQueries({ queryKey: ["messages"] });
        void queryClient.invalidateQueries({ queryKey: ["files"] });
        void queryClient.invalidateQueries({ queryKey: ["overview"] });
      }
      if (event.type === "task.action" || event.type === "task.updated" || event.type === "task.created") {
        const status = event.data?.status;
        if (status === "partial") toast.push("任务部分同步，请查看详情", "info");
        if (status === "failed") toast.push("任务操作失败，请重试", "error");
        void queryClient.invalidateQueries({ queryKey: ["tasks"] });
        void queryClient.invalidateQueries({ queryKey: ["overview"] });
        void queryClient.invalidateQueries({ queryKey: ["conversation-messages"] });
      }
    },
    [me?.user?.id, queryClient, toast],
  );

  useWebSocket(onEvent, setConnected, Boolean(me));

  const overview = useQuery({
    queryKey: ["overview"],
    queryFn: api.overview,
    enabled: Boolean(me),
    refetchInterval: 5_000,
  });
  const platformStatus = useQuery({
    queryKey: ["platform-status"],
    queryFn: api.platformStatus,
    enabled: Boolean(me),
    refetchInterval: 15_000,
  });
  // The sidebar summary below used to speak only about channel processes, so it
  // claimed "3/3 个平台已连接" while the health strip said "有通道异常" — two
  // contradictory statements on the same screen. A channel thread can be running
  // while its credentials are dead, which is exactly the DingTalk dws case.
  // Health wins for the summary text; the sidebar must never contradict it.
  const platformHealth = useQuery({
    queryKey: ["platform-health"],
    queryFn: api.platformHealth,
    enabled: Boolean(me),
    refetchInterval: 30_000,
    retry: 1,
  });


  // An OAuth failure redirects back with ?auth_error=...; a toast makes sure it
  // is noticed even when the user is looking at another panel.
  useEffect(() => {
    if (authError) toast.push(`平台绑定未完成：${authError}`, "error");
  }, [authError, toast]);

  if (loading) {
    return (
      <div className="boot-screen">
        <div className="brand-mark large">R</div>
        <div className="boot-text">正在连接消息台…</div>
      </div>
    );
  }
  if (!me) {
    const target = authError ? `/login?auth_error=${encodeURIComponent(authError)}` : "/login";
    return <Navigate to={target} replace state={{ from: location.pathname }} />;
  }

  const navItems = [
    { to: "/", label: "会话", icon: <Inbox size={18} />, count: overview.data?.unread },
    {
      to: "/tasks",
      label: "待办",
      icon: <CheckSquare size={18} />,
      count: overview.data?.active_tasks,
    },
    { to: "/files", label: "文件", icon: <Files size={18} />, count: undefined },
    { to: "/people", label: "人物", icon: <Users size={18} />, count: undefined },
    { to: "/auto-reply", label: "自动回复", icon: <Bot size={18} />, count: undefined },
    { to: "/settings", label: "平台配置", icon: <SettingsIcon size={18} />, count: undefined },
  ];

  const platformEntries = Object.entries(platformStatus.data?.platforms || {});
  const failedPlatforms = platformEntries
    .filter(([, value]) => value.state === "error")
    .map(([key]) => platformMeta[key as keyof typeof platformMeta]?.label || key);
  const runningPlatforms = platformEntries.filter(([, value]) => value.state === "running").length;
  const enabledPlatforms = platformEntries.filter(([, value]) => value.state !== "disabled").length;

  // 侧栏的平台计数/待处理数与健康条共用同一个判定（utils.platformHealthTone）：
  // 以 /api/platforms/health 的 per-platform level 为主，warning 计入待处理，
  // 令牌 ≤30 分钟的提前预警也计入 —— 侧栏与健康条不再各说各话。
  const healthPlatforms = healthPlatformEntries(platformHealth.data);
  const healthAttention = healthAttentionEntries(platformHealth.data);
  const healthAttentionNames = healthAttention.map(
    ([key]) => platformMeta[key as keyof typeof platformMeta]?.label || key,
  );
  const healthOkPlatforms = healthPlatforms.filter(
    ([, item]) => platformHealthTone(item) === "ok",
  );
  const healthErrorNames = healthPlatforms
    .filter(([, item]) => platformHealthTone(item) === "error")
    .map(([key]) => platformMeta[key as keyof typeof platformMeta]?.label || key);
  const healthReady = Boolean(platformHealth.data) && platformHealth.data?.overall !== "unknown";
  // 健康接口走 `unknown_health` 兜底（overall=unknown、三行 channel=unknown、
  // level=ok）：此时不能把「健康检查没跑成」当成正常，也不能把 3 行都算成
  // 「待处理」；侧栏与健康条统一说「状态未知」，并退回通道进程数作参考。
  const healthUnknown = Boolean(platformHealth.data) && platformHealth.data?.overall === "unknown";
  // 只有健康数据尚未到达、或探针失败时才退回「通道进程数」这一旧口径，
  // 避免闪烁成 0 或把未知说成「3/3 正常」。
  const healthyCount = healthReady ? healthOkPlatforms.length : runningPlatforms;
  const totalCount = healthReady ? healthPlatforms.length : enabledPlatforms;

  const sidebarTitle = healthUnknown
    ? "通道状态未知"
    : healthAttention.length
      ? healthErrorNames.length
        ? "平台配置待处理"
        : "有通道需要关注"
      : failedPlatforms.length
        ? "平台配置待处理"
        : me.demo_mode
          ? "三平台已接入"
          : healthReady
            ? healthyCount > 0
              ? "平台已接入"
              : "等待平台连接"
            : runningPlatforms
              ? "平台已接入"
              : "等待平台连接";
  const sidebarDetail = healthUnknown
    ? `健康检查未完成，通道运行 ${runningPlatforms}/${enabledPlatforms || 0} 个`
    : healthReady
      ? `${healthyCount}/${totalCount} 个平台正常${
          healthAttention.length
            ? ` · ${healthAttention.length} 项待处理${healthAttentionNames.length ? `（${healthAttentionNames.join("、")}）` : ""}`
            : ""
        }`
      : me.demo_mode
        ? "飞书 · 钉钉 · 企业微信"
        : failedPlatforms.length
          ? `${failedPlatforms.join("、")}配置异常`
          : `${healthyCount}/${totalCount || 0} 个平台已连接`;
  const sidebarLine = healthUnknown
    ? "健康状态未知（不影响消息收发）"
    : healthAttention.length
      ? healthErrorNames.length
        ? `${healthErrorNames.join("、")}：通道异常`
        : `${healthAttentionNames.join("、")}：凭据需更新`
      : failedPlatforms.length
        ? `${failedPlatforms.join("、")}：配置错误`
        : connected
          ? "实时通道已连接"
          : "正在重连…";

  return (
    <div className="app-shell">
      <aside className={cn("sidebar", mobileNav && "open")}>
        <div className="sidebar-brand">
          <div className="brand-mark">R</div>
          <div>
            <div className="brand-name">Relay</div>
            <div className="brand-sub">统一消息台</div>
          </div>
          <button className="icon-button mobile-only" onClick={() => setMobileNav(false)} aria-label="关闭菜单">
            <X size={18} />
          </button>
        </div>

        {/*
          The old markup was a <button> that only did navigate("/"): it looked
          like a search box, promised "搜索消息、待办" and ⌘K, and then just went
          to the inbox. It is now a real input that filters the conversation list
          through the ?q= parameter.
        */}
        <form
          className="search-pill"
          role="search"
          onSubmit={(event) => {
            event.preventDefault();
            const query = sidebarQuery.trim();
            navigate(query ? `/?q=${encodeURIComponent(query)}` : "/");
            setMobileNav(false);
          }}
        >
          <Search size={15} />
          <input
            ref={searchRef}
            value={sidebarQuery}
            onChange={(event) => setSidebarQuery(event.target.value)}
            placeholder="搜索会话、联系人"
            aria-label="搜索会话"
          />
          {sidebarQuery ? (
            <button
              type="button"
              className="search-clear"
              aria-label="清除搜索"
              onClick={() => {
                setSidebarQuery("");
                navigate("/");
              }}
            >
              ✕
            </button>
          ) : (
            <kbd>⌘K</kbd>
          )}
        </form>

        <nav className="sidebar-nav">
          <div className="nav-caption">工作区</div>
          {navItems.map((item) => (
            <NavLink
              key={item.to}
              to={item.to}
              end={item.to === "/"}
              className={({ isActive }) => cn("nav-item", isActive && "active")}
              onClick={() => setMobileNav(false)}
            >
              {item.icon}
              <span>{item.label}</span>
              {typeof item.count === "number" && item.count > 0 && (
                <span className={cn("nav-count", item.to === "/" && "unread")}>{item.count}</span>
              )}
            </NavLink>
          ))}
        </nav>

        <div className="sidebar-card">
          <div className="sidebar-card-icon">
            <Sparkles size={16} />
          </div>
          <div>
            <strong>{sidebarTitle}</strong>
            <p>{sidebarDetail}</p>
            <span className={cn("connection-line", healthUnknown ? "offline" : healthAttention.length || failedPlatforms.length ? "error" : connected ? "online" : "offline")}>
              <Radio size={11} /> {sidebarLine}
            </span>
          </div>
        </div>

        <div className="sidebar-user">
          <Avatar name={me.user.display_name} size={36} />
          <div className="sidebar-user-info">
            <strong>{me.user.display_name}</strong>
            <span>{me.user.email || "平台登录用户"}</span>
          </div>
          <button className="icon-button" onClick={() => void logout()} title="退出登录">
            <LogOut size={16} />
          </button>
        </div>
      </aside>

      {mobileNav && <div className="sidebar-backdrop" onClick={() => setMobileNav(false)} />}

      <main className="main-shell">
        <div className="mobile-topbar">
          <button className="icon-button" onClick={() => setMobileNav(true)} aria-label="打开菜单">
            <Menu size={20} />
          </button>
          <div className="brand-inline">
            <div className="brand-mark small">R</div>
            <span>Relay</span>
          </div>
          <span className={cn("live-dot", connected ? "online" : "offline")} />
        </div>
        {/* B：顶部常驻通道健康条（用户要求放顶部，不折叠进设置页）。 */}
        <HealthBar />
        {/* 待办到期提醒：挂在健康条**之后**、主内容之前，既不遮挡健康条也不挤进页面布局；
            无到期任务时组件返回 null，不留占位空白。 */}
        <ReminderBanner />
        <Outlet />
        {authError && (
          <div className="global-auth-error" role="alert">
            <AlertTriangle size={16} />
            <div className="global-auth-error-body">
              <strong>平台绑定未完成</strong>
              <span>{authError}</span>
            </div>
            <button
              className="text-button"
              onClick={() => {
                const next = new URLSearchParams(searchParams);
                next.delete("auth_error");
                setSearchParams(next, { replace: true });
              }}
            >
              关闭
            </button>
          </div>
        )}
      </main>
    </div>
  );
}
