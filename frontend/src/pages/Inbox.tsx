import { useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ArrowLeft,
  Eye,
  EyeOff,
  Inbox as InboxIcon,
  Loader2,
  MessageSquare,
  MoreHorizontal,
  Plus,
  RefreshCw,
  Search,
  Trash2,
  TriangleAlert,
  Undo2,
  UserRound,
  Users,
} from "lucide-react";
import { api } from "../api";
import { useAuth } from "../AuthContext";
import type { Conversation, FileItem, Message, Platform, Task } from "../types";
import { cn, conversationId, formatDateLabel, formatTime, platformMeta } from "../utils";
import { useToast } from "../Toast";
import { ConversationComposer } from "../components/ConversationComposer";
import { CreateTaskModal } from "../components/CreateTaskModal";
import { FilePreview } from "../components/FilePreview";
import { MessageItem } from "../components/MessageItem";
import { Modal } from "../components/Modal";
import { StartConversationModal } from "../components/StartConversationModal";
import { Avatar, EmptyState, PlatformBadge } from "../components/Primitives";

const platforms: Array<"all" | Platform> = ["all", "feishu", "dingtalk", "wecom"];

/** 会话操作菜单的锚点：用 fixed 定位，避免被会话列表的 overflow 裁掉。 */
interface ConversationMenuState {
  conversation: Conversation;
  /** 菜单右边缘的屏幕坐标（菜单向左展开）。 */
  left: number;
  top: number;
}

export function InboxPage() {
  const { me } = useAuth();
  const navigate = useNavigate();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  const focus = params.get("focus");
  // 待办页「从消息创建」跳转过来时带的一次性引导标记（P2-3 / frontend-ux 协调）。
  const pickTask = params.get("pick") === "task";
  const platformParam = params.get("platform");
  const initialPlatform: "all" | Platform =
    platformParam === "feishu" || platformParam === "dingtalk" || platformParam === "wecom"
      ? platformParam
      : "all";
  const [platform, setPlatform] = useState<"all" | Platform>(initialPlatform);
  // Seed from ?q= so the sidebar search box can hand a query to this page.
  const urlQ = params.get("q") ?? "";
  const [q, setQ] = useState(urlQ);
  // The Inbox usually stays mounted while the user types in the sidebar search
  // box, so a state initialiser alone would ignore later navigations. Track the
  // URL value and adopt it whenever it changes.
  const lastUrlQ = useRef(urlQ);
  useEffect(() => {
    if (urlQ === lastUrlQ.current) return;
    lastUrlQ.current = urlQ;
    setQ(urlQ);
  }, [urlQ]);
  const [selectedId, setSelectedId] = useState<string | null>(params.get("chat"));
  const [replyTo, setReplyTo] = useState<Message | null>(null);
  const [createFor, setCreateFor] = useState<Message | null>(null);
  const [preview, setPreview] = useState<FileItem | null>(null);
  const [startOpen, setStartOpen] = useState(false);
  const [highlighted, setHighlighted] = useState<string | null>(null);
  const [menu, setMenu] = useState<ConversationMenuState | null>(null);
  // 「显示已隐藏」：默认关闭（隐藏的会话不该占列表），打开后连隐藏会话一起拉。
  const [showHidden, setShowHidden] = useState(false);
  const [deleteTarget, setDeleteTarget] = useState<Conversation | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);

  const conversationsQuery = useQuery({
    queryKey: ["conversations", platform, q, showHidden],
    queryFn: () =>
      api.conversations({
        platform: platform === "all" ? undefined : platform,
        q: q || undefined,
        include_hidden: showHidden,
      }),
    refetchInterval: 5000,
  });

  const focusMessageQuery = useQuery({
    queryKey: ["message-focus", focus],
    queryFn: () => api.message(focus!),
    enabled: Boolean(focus),
  });

  const messagesQuery = useQuery({
    queryKey: ["conversation-messages", selectedId],
    queryFn: () => api.conversationMessages(selectedId!),
    enabled: Boolean(selectedId),
    refetchInterval: 5000,
  });

  const conversations = conversationsQuery.data?.items || [];
  const linkedPlatforms = new Set((me?.accounts || []).map((account) => account.platform));
  const selected = useMemo(
    () => conversations.find((item) => item.id === selectedId) || null,
    [conversations, selectedId],
  );
  const messages = messagesQuery.data?.items || [];

  const groups = useMemo(() => {
    const result: { label: string; messages: Message[] }[] = [];
    for (const message of messages) {
      const label = formatDateLabel(message.created_at);
      const last = result[result.length - 1];
      if (last && last.label === label) last.messages.push(message);
      else result.push({ label, messages: [message] });
    }
    return result;
  }, [messages]);

  useEffect(() => {
    if (conversations.length === 0) return;
    if (selectedId) return;
    setSelectedId(conversations[0].id);
  }, [conversations, selectedId]);

  useEffect(() => {
    const message = focusMessageQuery.data;
    if (!message?.platform_chat_id) return;
    setSelectedId(conversationId(message.platform, message.platform_chat_id));
  }, [focusMessageQuery.data]);

  useEffect(() => {
    setReplyTo(null);
  }, [selectedId]);

  useEffect(() => {
    if (!selectedId) return;
    void (async () => {
      try {
        await api.markConversationRead(selectedId);
        await queryClient.invalidateQueries({ queryKey: ["conversations"] });
        await queryClient.invalidateQueries({ queryKey: ["overview"] });
      } catch {
        /* keep the badge if marking read fails */
      }
    })();
  }, [messages.length, queryClient, selectedId]);

  useEffect(() => {
    const container = scrollRef.current;
    if (!container) return;
    if (focus) {
      const timer = window.setTimeout(() => {
        const element = document.getElementById(`message-${focus}`);
        if (!element) return;
        element.scrollIntoView({ behavior: "smooth", block: "center" });
        setHighlighted(focus);
      }, 180);
      const clear = window.setTimeout(() => setHighlighted(null), 4200);
      return () => {
        window.clearTimeout(timer);
        window.clearTimeout(clear);
      };
    }
    requestAnimationFrame(() => {
      container.scrollTop = container.scrollHeight;
    });
  }, [focus, messages.length, selectedId]);

  const selectConversation = (conversation: Conversation) => {
    setSelectedId(conversation.id);
    const next = new URLSearchParams(params);
    next.set("chat", conversation.id);
    next.delete("focus");
    // 选择会话即视为已进入「从消息创建待办」的下一步，清掉一次性引导标记。
    next.delete("pick");
    setParams(next, { replace: true });
  };

  const clearFocus = () => {
    const next = new URLSearchParams(params);
    next.delete("focus");
    setParams(next, { replace: true });
  };

  const clearPick = () => {
    const next = new URLSearchParams(params);
    next.delete("pick");
    setParams(next, { replace: true });
  };

  const loginPlatform = (item: Platform) => {
    if (!me?.configured?.[item]) {
      toast.push(`${platformMeta[item].label} OAuth 尚未配置`, "info");
      return;
    }
    const next = `/?platform=${item}`;
    window.location.href = `/api/auth/${item}/start?next=${encodeURIComponent(next)}`;
  };

  const choosePlatform = (item: "all" | Platform) => {
    if (item !== "all" && !linkedPlatforms.has(item)) {
      loginPlatform(item);
      return;
    }
    setPlatform(item);
    setSelectedId(null);
    const next = new URLSearchParams(params);
    if (item === "all") next.delete("platform");
    else next.set("platform", item);
    setParams(next, { replace: true });
  };

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    if (selectedId) {
      void queryClient.invalidateQueries({ queryKey: ["conversation-messages", selectedId] });
    }
  };

  const onCreatedTask = async (task: Task) => {
    await queryClient.invalidateQueries({ queryKey: ["conversations"] });
    await queryClient.invalidateQueries({ queryKey: ["conversation-messages"] });
    await queryClient.invalidateQueries({ queryKey: ["tasks"] });
    await queryClient.invalidateQueries({ queryKey: ["overview"] });
    toast.push("已创建待办，可前往待办页处理", "success");
    setCreateFor(null);
    navigate(`/tasks?focus=${task.id}`);
  };

  /* ------------------------------------------------------------ 会话隐藏/删除 */

  // 菜单是 fixed 定位的浮层：点击空白、按 Esc、滚动、切换会话时都要收起，
  // 否则它会一直挂在屏幕上，盖住别的会话操作入口。
  useEffect(() => {
    if (!menu) return;
    const close = () => setMenu(null);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") close();
    };
    window.addEventListener("mousedown", close);
    window.addEventListener("keydown", onKey);
    window.addEventListener("scroll", close, true);
    window.addEventListener("resize", close);
    return () => {
      window.removeEventListener("mousedown", close);
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("resize", close);
    };
  }, [menu]);

  const openMenu = (event: ReactMouseEvent<HTMLElement>, conversation: Conversation) => {
    event.preventDefault();
    event.stopPropagation();
    const rect = event.currentTarget.getBoundingClientRect();
    setMenu({ conversation, left: rect.right, top: rect.bottom + 4 });
  };

  const afterConversationChange = (conversation: Conversation) => {
    void queryClient.invalidateQueries({ queryKey: ["conversations"] });
    void queryClient.invalidateQueries({ queryKey: ["overview"] });
    void queryClient.invalidateQueries({ queryKey: ["conversation-messages", conversation.id] });
    // 被操作的会话如果正开着，清掉选中，避免右栏停在一个已经不存在的会话上。
    if (selectedId === conversation.id) setSelectedId(null);
  };

  const hideConversation = async (conversation: Conversation) => {
    setMenu(null);
    setPendingId(conversation.id);
    try {
      await api.hideConversation(conversation.id);
      afterConversationChange(conversation);
      toast.push("已隐藏，可在搜索中找回", "success");
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "隐藏失败，请重试", "error");
    } finally {
      setPendingId(null);
    }
  };

  const unhideConversation = async (conversation: Conversation) => {
    setMenu(null);
    setPendingId(conversation.id);
    try {
      await api.unhideConversation(conversation.id);
      afterConversationChange(conversation);
      toast.push("已恢复显示", "success");
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "恢复失败，请重试", "error");
    } finally {
      setPendingId(null);
    }
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      const result = await api.deleteConversation(deleteTarget.id);
      afterConversationChange(deleteTarget);
      toast.push(
        `已删除该会话的 ${result.deleted_messages} 条聊天记录，文件与待办已保留`,
        "success",
      );
      setDeleteTarget(null);
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "删除失败，请重试", "error");
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="page conversation-page">
      <header className="page-head conversation-head">
        <div className="conversation-title-row">
          <h1>会话</h1>
          <span className="live-pill">
            <span className="live-dot online" /> 实时
          </span>
          {/* P3-5：全页只保留这一个刷新入口（放在标题行里，移动端 .page-actions
              会被隐藏；原来的列表刷新图标与聊天头部刷新图标都是重复入口）。 */}
          <button className="button secondary small" onClick={refresh} title="刷新会话与消息">
            <RefreshCw size={14} /> 刷新
          </button>
        </div>
      </header>

      {focus && (
        <div className="focus-banner">
          <MessageSquare size={15} />
          正在定位原消息
          <button className="text-button" onClick={clearFocus}>
            取消定位
          </button>
        </div>
      )}

      {pickTask && (
        <div className="focus-banner" role="status">
          <MessageSquare size={15} />
          从下方消息流里选一条消息，点击「转为待办」或「智能提取」即可创建待办。
          <button className="text-button" onClick={clearPick}>
            知道了
          </button>
        </div>
      )}

      <div className="conversation-layout">
        <aside className="conversation-sidebar card">
          <div className="conversation-sidebar-head">
            <div>
              <h2>全部会话</h2>
              <span>{conversations.length} 个</span>
            </div>
            <div className="conversation-sidebar-actions">
              <button
                className="button primary small"
                onClick={() => setStartOpen(true)}
                title="发起私聊"
              >
                <Plus size={14} /> 发起
              </button>
            </div>
          </div>

          <div className="conversation-filters">
            <div className="conversation-chips">
              {platforms.map((item) => (
                <button
                  key={item}
                  className={cn("conversation-chip", platform === item && "active")}
                  onClick={() => choosePlatform(item)}
                >
                  {item === "all" ? (
                    "全部"
                  ) : (
                    <>
                      <span className="platform-dot" style={{ background: platformMeta[item].color }} />
                      {platformMeta[item].label}
                      {!linkedPlatforms.has(item) && (
                        <span className="platform-login-hint">
                          {me?.configured?.[item] ? "登录" : "未配置"}
                        </span>
                      )}
                    </>
                  )}
                </button>
              ))}
            </div>
            <label className="search-input conversation-search">
              <Search size={14} />
              <input
                value={q}
                onChange={(event) => setQ(event.target.value)}
                placeholder="搜索会话"
              />
              {q && <button onClick={() => setQ("")}>✕</button>}
            </label>
            {/*
              「不显示」只是不显示，消息一条都没删。这个开关让用户知道它们还在，
              打开后连隐藏会话一起列出（后端 include_hidden=true），也能在这里直接恢复。
            */}
            <div className="conversation-hidden-row">
              <button
                className={cn("conversation-hidden-toggle", showHidden && "active")}
                onClick={() => setShowHidden((value) => !value)}
                title={showHidden ? "隐藏的会话已一并显示" : "隐藏的会话仍在，可搜索找回"}
                aria-pressed={showHidden}
              >
                {showHidden ? <Eye size={12} /> : <EyeOff size={12} />}
                显示已隐藏
              </button>
            </div>
          </div>

          <div className="conversation-scroll">
            {conversationsQuery.isLoading && (
              <div className="list-loading">
                <Loader2 className="spin" size={18} /> 正在加载会话…
              </div>
            )}
            {conversationsQuery.isError && (
              <div className="list-error">加载失败：{(conversationsQuery.error as Error).message}</div>
            )}
            {!conversationsQuery.isLoading && conversations.length === 0 && (
              q.trim() ? (
                // P1-2：有搜索词时不能显示全局空态，否则用户会以为消息丢了。
                <EmptyState
                  title={`没有找到匹配「${q.trim()}」的会话`}
                  description="换个关键词试试，或清除搜索查看全部会话。"
                  icon={<Search size={24} />}
                  action={
                    <button className="button secondary small" onClick={() => setQ("")}>
                      清除搜索
                    </button>
                  }
                />
              ) : platform !== "all" ? (
                <EmptyState
                  title={`${platformMeta[platform].label}下还没有会话`}
                  description="机器人收到该平台的消息后，会话会出现在这里。也可以切回「全部」查看其它平台。"
                  icon={<InboxIcon size={24} />}
                  action={
                    <button className="button secondary small" onClick={() => choosePlatform("all")}>
                      查看全部平台
                    </button>
                  }
                />
              ) : (
                <EmptyState
                  title="还没有会话"
                  description="机器人收到飞书、钉钉或企业微信消息后，群聊和私聊会分别出现在这里。"
                  icon={<InboxIcon size={24} />}
                />
              )
            )}
            {conversations.map((conversation) => (
              <div
                className={cn("conversation-item-wrap", pendingId === conversation.id && "busy")}
                key={conversation.id}
              >
                <button
                  className={cn("conversation-item", selectedId === conversation.id && "active")}
                  onClick={() => selectConversation(conversation)}
                  onContextMenu={(event) => openMenu(event, conversation)}
                >
                  <Avatar
                    name={conversation.title}
                    size={42}
                    muted={conversation.chat_type !== "group"}
                  />
                  <div className="conversation-item-main">
                    <div className="conversation-item-top">
                      {/* P2-6：同名会话（如同一联系人在飞书/钉钉/企微各有一条）需要
                          文字化的平台徽标才能区分；标题仍可省略，徽标不参与收缩。 */}
                      <span
                        style={{
                          display: "flex",
                          alignItems: "center",
                          gap: 6,
                          minWidth: 0,
                          flex: "1 1 auto",
                        }}
                      >
                        <strong title={conversation.title}>{conversation.title}</strong>
                        <PlatformBadge platform={conversation.platform} compact />
                      </span>
                      <span className="conversation-item-end">
                        {conversation.hidden && <span className="conversation-hidden-tag">已隐藏</span>}
                        {conversation.unread_count > 0 && (
                          <span className="conversation-unread">
                            {conversation.unread_count > 99 ? "99+" : conversation.unread_count}
                          </span>
                        )}
                        <span className="conversation-time">{formatTime(conversation.last_at)}</span>
                      </span>
                    </div>
                    <div className="conversation-item-sub">
                      <span className="conversation-preview">
                        {conversation.last_sender_name && (
                          <em>{conversation.last_sender_name === "我" ? "我" : conversation.last_sender_name}：</em>
                        )}
                        {conversation.last_message}
                      </span>
                    </div>
                  </div>
                </button>
                {/*
                  会话操作入口：悬停/聚焦才出现的小按钮，**不参与原有布局**（absolute），
                  所以会话项的间距、高度与改动前完全一致。右键同样打开同一个菜单。
                */}
                <button
                  className="conversation-item-more"
                  onClick={(event) => openMenu(event, conversation)}
                  onContextMenu={(event) => openMenu(event, conversation)}
                  aria-label={`${conversation.title} 的会话操作`}
                  aria-haspopup="menu"
                  title="会话操作"
                >
                  {pendingId === conversation.id ? (
                    <Loader2 size={14} className="spin" />
                  ) : (
                    <MoreHorizontal size={14} />
                  )}
                </button>
              </div>
            ))}
          </div>
        </aside>

        <section className="chat-panel card">
          {selected ? (
            <>
              <header className="chat-header">
                <button
                  className="icon-button small chat-back"
                  onClick={() => setSelectedId(null)}
                  aria-label="返回会话列表"
                >
                  <ArrowLeft size={16} />
                </button>
                <Avatar name={selected.title} size={42} muted={selected.chat_type !== "group"} />
                <div className="chat-title">
                  <h2>{selected.title}</h2>
                  <div>
                    <PlatformBadge platform={selected.platform} compact />
                    <span className="chat-type">
                      {selected.chat_type === "group" ? <Users size={13} /> : <UserRound size={13} />}
                      {selected.chat_type === "group" ? "群聊" : "私聊"}
                    </span>
                    <span className="chat-count">{selected.message_count} 条消息</span>
                  </div>
                </div>
              </header>

              <div className="chat-history" ref={scrollRef}>
                {messagesQuery.isLoading && (
                  <div className="list-loading">
                    <Loader2 className="spin" size={18} /> 正在加载消息…
                  </div>
                )}
                {messagesQuery.isError && (
                  <div className="list-error">加载失败：{(messagesQuery.error as Error).message}</div>
                )}
                {!messagesQuery.isLoading && messages.length === 0 && (
                  <EmptyState
                    title="这个会话还没有消息"
                    description="在下方输入内容，发送到当前群聊或私聊。"
                    icon={<MessageSquare size={24} />}
                  />
                )}
                {groups.map((group) => (
                  <div className="message-group" key={group.label}>
                    <div className="date-divider">
                      <span>{group.label}</span>
                    </div>
                    {group.messages.map((message) => (
                      <MessageItem
                        key={message.id}
                        message={message}
                        highlight={highlighted === message.id}
                        onReply={(item) => {
                          setReplyTo(item);
                          setCreateFor(null);
                          document.querySelector(".chat-composer")?.scrollIntoView({
                            behavior: "smooth",
                            block: "end",
                          });
                        }}
                        onCreateTask={(item) => setCreateFor(item)}
                        onOpenTask={(taskId) => navigate(`/tasks?focus=${taskId}`)}
                        onOpenFile={(fileId) => {
                          const file = message.files.find((item) => item.id === fileId);
                          if (file) setPreview(file);
                        }}
                      />
                    ))}
                  </div>
                ))}
              </div>

              <ConversationComposer
                conversation={selected}
                replyTo={replyTo}
                onClearReply={() => setReplyTo(null)}
                onSent={() => {
                  requestAnimationFrame(() => {
                    const container = scrollRef.current;
                    if (container) container.scrollTop = container.scrollHeight;
                  });
                }}
              />
            </>
          ) : (
            <EmptyState
              title="选择一个会话"
              description="左侧每个群聊和私聊都是独立的会话，打开后即可查看上下文并直接回复。"
              icon={<MessageSquare size={28} />}
            />
          )}
        </section>
      </div>

      {createFor && (
        <CreateTaskModal
          message={createFor}
          onClose={() => setCreateFor(null)}
          onCreated={(task) => void onCreatedTask(task)}
        />
      )}
      {startOpen && (
        <StartConversationModal
          onClose={() => setStartOpen(false)}
          onStarted={(conversationId) => {
            setStartOpen(false);
            setSelectedId(conversationId);
            setParams({ chat: conversationId });
            void queryClient.invalidateQueries({ queryKey: ["conversations"] });
            void queryClient.invalidateQueries({ queryKey: ["conversation-messages", conversationId] });
          }}
        />
      )}
      {preview && (
        <FilePreview
          file={preview}
          onClose={() => setPreview(null)}
          onLocate={(messageId) => {
            setPreview(null);
            const message = messages.find((item) => item.id === messageId);
            const chatId = message?.platform_chat_id;
            if (chatId && message) {
              const id = conversationId(message.platform, chatId);
              setSelectedId(id);
              setParams({ chat: id, focus: messageId });
            }
          }}
        />
      )}

      {/* 会话操作菜单：fixed 浮层，不会被侧栏滚动容器裁切。 */}
      {menu && (
        <div
          className="conversation-menu"
          style={{ left: menu.left, top: menu.top }}
          role="menu"
          aria-label={`${menu.conversation.title} 的会话操作`}
          onMouseDown={(event) => event.stopPropagation()}
        >
          <div className="conversation-menu-head" title={menu.conversation.title}>
            {menu.conversation.title}
          </div>
          {menu.conversation.hidden ? (
            <button
              className="conversation-menu-item"
              role="menuitem"
              onClick={() => void unhideConversation(menu.conversation)}
            >
              <Undo2 size={14} /> 恢复显示
            </button>
          ) : (
            <button
              className="conversation-menu-item"
              role="menuitem"
              onClick={() => void hideConversation(menu.conversation)}
              title="消息全部保留，可在搜索中找回"
            >
              <EyeOff size={14} /> 不显示
            </button>
          )}
          <button
            className="conversation-menu-item danger"
            role="menuitem"
            onClick={() => {
              const target = menu.conversation;
              setMenu(null);
              setDeleteTarget(target);
            }}
          >
            <Trash2 size={14} /> 删除会话…
          </button>
        </div>
      )}

      {/* 二次确认：删的是消息，不是文件与待办。文案必须明写不可恢复。 */}
      <Modal
        open={Boolean(deleteTarget)}
        onClose={() => {
          if (deleting) return;
          setDeleteTarget(null);
        }}
        title="删除会话"
        subtitle={deleteTarget ? deleteTarget.title : undefined}
        footer={
          <>
            <button
              className="button ghost"
              onClick={() => setDeleteTarget(null)}
              disabled={deleting}
            >
              取消
            </button>
            <button
              className="button danger"
              onClick={() => void confirmDelete()}
              disabled={deleting}
            >
              {deleting ? <Loader2 size={14} className="spin" /> : <Trash2 size={14} />}
              确认删除
            </button>
          </>
        }
      >
        <div className="danger-note" role="alert">
          <TriangleAlert size={16} />
          <div>
            <strong>此操作不可恢复，将删除该会话的全部聊天记录（文件与待办会保留）。</strong>
            <p>
              删除后这些消息不再出现在会话、搜索与人物动态里；已下载的文件、由这些消息创建的待办
              都不会被删掉。若只是想让它从列表里消失，请改用「不显示」。
            </p>
          </div>
        </div>
        {deleteTarget && (
          <div className="delete-summary">
            <span>
              <PlatformBadge platform={deleteTarget.platform} compact />
              {deleteTarget.chat_type === "group" ? "群聊" : "私聊"}
            </span>
            <span>共 {deleteTarget.message_count} 条消息</span>
          </div>
        )}
      </Modal>
    </div>
  );
}
