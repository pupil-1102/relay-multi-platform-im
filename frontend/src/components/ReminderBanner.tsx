import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { AlarmClock, ArrowUpRight, BellRing, Check } from "lucide-react";
import { api } from "../api";
import { useToast } from "../Toast";
import type { TaskReminder } from "../types";
import {
  cn,
  dueStatusText,
  formatDateTime,
  platformMetaOf,
  remindOptionLabel,
} from "../utils";

/**
 * 顶部待办到期提醒横幅。
 *
 * 设计约束（用户明确要求「放在平台的顶部并且醒目」「一直显示直到处理」）：
 * - 挂在 `Layout` 的 `HealthBar` **之后**、`<Outlet />` 之前：健康条仍然第一个可见，
 *   横幅不会盖住它，也不会出现在主内容里挤乱页面布局。
 * - 滚动时常驻：健康条本身是 `sticky top:0`，所以横幅的 `top` 必须等于「健康条高度」，
 *   否则两者会叠在同一位置、横幅被更高 z-index 的健康条盖住。高度用 ResizeObserver
 *   实测（健康条展开/收起时高度会变），移动端再加 52px 的顶栏偏移。
 * - 只在有到期任务时渲染；无到期任务时**返回 null**，不留占位空白。
 * - 轮询 30 秒（与 HealthBar 一致）；接口失败时保留上一条成功结果，不闪烁、不报错。
 * - 平台名走 `platformMetaOf`，不硬编码。
 * - **不挤坏现有页面**：会话页的 `.conversation-layout` 用的是 `calc(100vh - 218px)`，
 *   凭空多出一条横幅会把输入框顶出首屏。所以横幅出现时把自身高度写到
 *   `document.documentElement` 的 `--reminder-banner-h` 上，由 CSS 从那个 100vh 里扣掉；
 *   横幅消失时再清掉变量，原布局分毫不动。
 */
const POLL_INTERVAL_MS = 30_000;

/** 移动端 `.mobile-topbar` 的高度（与 styles.css 的 52px 保持一致）。 */
const MOBILE_TOPBAR_HEIGHT = 52;

/** 会话页布局的高度补偿变量名，配套 styles.css 的 `.conversation-layout`。 */
const HEIGHT_VAR = "--reminder-banner-h";

export function ReminderBanner() {
  const navigate = useNavigate();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [stickyTop, setStickyTop] = useState(0);
  const bannerRef = useRef<HTMLElement>(null);

  // 横幅要贴在健康条下面常驻，而不是和它抢同一个 top:0。
  useEffect(() => {
    const measure = () => {
      const health = document.querySelector<HTMLElement>(".health-bar");
      const mobile = window.matchMedia("(max-width: 820px)").matches;
      setStickyTop((mobile ? MOBILE_TOPBAR_HEIGHT : 0) + (health?.offsetHeight ?? 0));
    };
    measure();
    const health = document.querySelector<HTMLElement>(".health-bar");
    let observer: ResizeObserver | null = null;
    if (health && typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(measure);
      observer.observe(health);
    }
    window.addEventListener("resize", measure);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", measure);
    };
  }, []);

  const reminders = useQuery({
    queryKey: ["task-reminders"],
    queryFn: api.taskReminders,
    refetchInterval: POLL_INTERVAL_MS,
    refetchIntervalInBackground: false,
    retry: 1,
    // 提醒横幅是常驻件：接口抖一下不该让横幅闪掉。
    placeholderData: (previous) => previous,
  });

  const items = reminders.data?.items ?? [];

  // 把横幅实际高度告诉 CSS，让会话页从 100vh 里扣掉这么多（见文件头注释）。
  // 无到期的分支也要跑，这样横幅消失时变量会被清掉、布局回到原样。
  useEffect(() => {
    const root = document.documentElement;
    const banner = bannerRef.current;
    if (!banner) {
      root.style.removeProperty(HEIGHT_VAR);
      return;
    }
    const sync = () => root.style.setProperty(HEIGHT_VAR, `${banner.offsetHeight}px`);
    sync();
    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(sync);
      observer.observe(banner);
    }
    window.addEventListener("resize", sync);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", sync);
      root.style.removeProperty(HEIGHT_VAR);
    };
  }, [items.length]);

  if (items.length === 0) return null;

  const goHandle = (taskId: string) => {
    navigate(`/tasks?focus=${encodeURIComponent(taskId)}`);
  };

  const dismiss = async (taskId: string) => {
    try {
      await api.dismissTaskReminder(taskId);
      // 本地立刻摘除，避免要等下一次轮询才消失。
      queryClient.setQueryData<{ now: string; items: TaskReminder[] }>(
        ["task-reminders"],
        (current) =>
          current ? { ...current, items: current.items.filter((item) => item.id !== taskId) } : current,
      );
      void queryClient.invalidateQueries({ queryKey: ["task-reminders"] });
      toast.push("已标记为知道了，不再提醒这条待办", "info");
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "操作失败，请重试", "error");
    }
  };

  return (
    <section
      className="reminder-banner"
      ref={bannerRef}
      style={{ top: stickyTop }}
      role="alert"
      aria-live="assertive"
      aria-label="待办到期提醒"
    >
      <div className="reminder-banner-head">
        <span className="reminder-banner-icon">
          <BellRing size={15} />
        </span>
        <strong>
          {items.length} 条待办已到提醒时间
        </strong>
        <span className="reminder-banner-hint">处理后自动消失；点「知道了」可先收起</span>
      </div>

      <ul className="reminder-list">
        {items.map((item) => {
          const platform = item.source_platform ? platformMetaOf(item.source_platform) : null;
          return (
            <li className={cn("reminder-item", item.is_overdue && "overdue")} key={item.id}>
              <span className="reminder-item-main">
                <span className="reminder-item-title">{item.title}</span>
                <span className="reminder-item-meta">
                  <span className={cn("reminder-due", item.is_overdue && "overdue")}>
                    <AlarmClock size={11} />
                    {dueStatusText(item.minutes_until_due, item.is_overdue, item.overdue_minutes)}
                  </span>
                  {item.due_at && <span className="reminder-item-sub">截止 {formatDateTime(item.due_at)}</span>}
                  {platform && (
                    <span className="reminder-item-sub" style={{ color: platform.color }}>
                      {platform.label}
                    </span>
                  )}
                  <span className="reminder-item-sub">{remindOptionLabel(item.remind_before_minutes)}</span>
                </span>
              </span>
              <span className="reminder-item-actions">
                <button className="reminder-action primary" onClick={() => goHandle(item.id)}>
                  <ArrowUpRight size={12} /> 去处理
                </button>
                <button className="reminder-action" onClick={() => void dismiss(item.id)}>
                  <Check size={12} /> 知道了
                </button>
              </span>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
