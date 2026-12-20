import type {
  ActionResponse,
  AuthMe,
  AutoReplyAttachment,
  AutoReplyLogItem,
  AutoReplyRule,
  Contact,
  ConversationPage,
  DingTalkQrStart,
  DwsAuthStart,
  DwsAuthStatus,
  FileItem,
  FileOpenResponse,
  Message,
  MessageContext,
  MessagePage,
  PeoplePage,
  PersonDetail,
  Platform,
  PlatformConfigItem,
  PlatformHealth,
  Task,
  TaskList,
  TaskExtractResult,
  TaskReminder,
  TaskStatus,
  StartConversationResponse,
} from "./types";

export interface AutoReplyRuleInput {
  name: string;
  platform: Platform | null;
  match_type: "keyword" | "any";
  keywords: string;
  reply_text: string;
  attachment_file_id?: string | null;
  enabled: boolean;
  priority: number;
  cooldown_seconds: number;
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await fetch(path, {
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init.headers || {}) },
    ...init,
  });
  if (!response.ok) {
    let message = `请求失败 (${response.status})`;
    try {
      const body = await response.json();
      if (typeof body.detail === "string") message = body.detail;
      else if (Array.isArray(body.detail)) message = body.detail.map((x: any) => x.msg).join("；");
    } catch {
      /* ignore */
    }
    throw new ApiError(response.status, message);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export const api = {
  me: () => request<AuthMe>("/api/auth/me"),
  authConfig: () =>
    request<{
      demo_mode: boolean;
      dev_login: boolean;
      allow_registration: boolean;
      demo_login: { email: string; password: string } | null;
      configured: Record<Platform, boolean>;
    }>("/api/auth/config"),
  devLogin: () => request<AuthMe>("/api/auth/dev-login", { method: "POST" }),
  register: (body: { email: string; password: string; display_name?: string }) =>
    request<AuthMe>("/api/auth/register", { method: "POST", body: JSON.stringify(body) }),
  loginWithPassword: (body: { email: string; password: string }) =>
    request<AuthMe>("/api/auth/login", { method: "POST", body: JSON.stringify(body) }),
  changePassword: (body: { password: string; current_password?: string }) =>
    request<AuthMe>("/api/auth/password", { method: "POST", body: JSON.stringify(body) }),
  unbindPlatformAccount: (platform: Platform) =>
    request<AuthMe>(`/api/auth/accounts/${platform}`, { method: "DELETE" }),
  logout: () => request<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),

  /* ---------------------------------------------------------------- 钉钉双二维码登录 */

  /**
   * 流程 A · 第 1 步：申请一次扫码登录所需的 OAuth 参数。
   *
   * 需要已登录 Relay（后端 401）；返回的 `state` 是**凭据**，前端只在内存里传给
   * `DTFrameLogin`，绝不写 storage / URL / console。
   */
  dingtalkQrStart: () => request<DingTalkQrStart>("/api/auth/dingtalk/qr-start"),

  /**
   * 流程 A · 第 2 步：把 `DTFrameLogin` 回调拿到的 authCode 交给后端换票。
   *
   * **必须是 POST**：authCode 与 state 是凭据，出现在 URL query 会进浏览器历史、
   * Referer 与 access log（契约 §2.1 A.1 / SEC-3）。响应就是 `AuthMe` 的形状，
   * 后端同时 `set_session_cookie`，前端据此刷新 `me`。
   */
  dingtalkQrCallback: (body: { auth_code: string; state: string }) =>
    request<AuthMe>("/api/auth/dingtalk/qr-callback", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /** 流程 B · 发起 dws 授权，返回不透明 `flow_id` 与后端生成的 SVG 二维码原文。 */
  dwsAuthStart: () =>
    request<DwsAuthStart>("/api/auth/dingtalk/dws/start", { method: "POST" }),

  /**
   * 流程 B · 轮询授权状态。`flow_id` 是不透明句柄（不是 dws 的 flowId 原值），
   * 按契约走 query 参数；它本身不是凭据。
   */
  dwsAuthStatus: (flowId: string) =>
    request<DwsAuthStatus>(
      `/api/auth/dingtalk/dws/status?flow_id=${encodeURIComponent(flowId)}`,
    ),

  /** 流程 B · 取消：后端负责终止子进程，前端只负责不再轮询。 */
  dwsAuthCancel: (flowId: string) =>
    request<{ ok?: boolean }>("/api/auth/dingtalk/dws/cancel", {
      method: "POST",
      body: JSON.stringify({ flow_id: flowId }),
    }),

  messages: (params: { platform?: string; q?: string; before?: string; limit?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.platform) query.set("platform", params.platform);
    if (params.q) query.set("q", params.q);
    if (params.before) query.set("before", params.before);
    query.set("limit", String(params.limit ?? 60));
    return request<MessagePage>(`/api/messages?${query.toString()}`);
  },
  messageContext: (id: string, before = 20, after = 20) =>
    request<MessageContext>(`/api/messages/${id}/context?before=${before}&after=${after}`),
  message: (id: string) => request<Message>(`/api/messages/${id}`),

  conversations: (params: {
    platform?: string;
    q?: string;
    limit?: number;
    /** true 时连「不显示」的会话一起返回（会话列表的「显示已隐藏」开关用）。 */
    include_hidden?: boolean;
  } = {}) => {
    const query = new URLSearchParams();
    if (params.platform) query.set("platform", params.platform);
    if (params.q) query.set("q", params.q);
    if (params.limit) query.set("limit", String(params.limit));
    if (params.include_hidden) query.set("include_hidden", "true");
    return request<ConversationPage>(`/api/conversations?${query.toString()}`);
  },
  /**
   * 会话「不显示」：只置 hidden 标记，消息一条不删。
   * 隐藏后默认列表不可见，但带 q 搜索仍能找回，也能按 id 直接打开继续对话。
   */
  hideConversation: (id: string) =>
    request<{ ok: boolean; conversation_id: string; hidden: boolean }>(
      `/api/conversations/${encodeURIComponent(id)}/hide`,
      { method: "POST" },
    ),
  unhideConversation: (id: string) =>
    request<{ ok: boolean; conversation_id: string; hidden: boolean }>(
      `/api/conversations/${encodeURIComponent(id)}/unhide`,
      { method: "POST" },
    ),
  /**
   * 删除会话：**物理删除该会话的全部消息**，文件与待办保留。
   * 后端要求显式 `confirm=true`，这里固定传 true——不可恢复的二次确认由调用方的
   * 弹窗负责，绝不在没有用户确认的情况下调用本方法。
   */
  deleteConversation: (id: string) =>
    request<{
      ok: boolean;
      conversation_id: string;
      deleted_messages: number;
      files_kept: number;
    }>(`/api/conversations/${encodeURIComponent(id)}?confirm=true`, { method: "DELETE" }),
  conversationMessages: (id: string, before?: string, limit = 200) => {
    const query = new URLSearchParams({ limit: String(limit) });
    if (before) query.set("before", before);
    return request<MessagePage>(
      `/api/conversations/${encodeURIComponent(id)}/messages?${query.toString()}`,
    );
  },
  conversationMembers: (id: string) =>
    request<{ items: { id: string; name: string }[]; error?: string }>(
      `/api/conversations/${encodeURIComponent(id)}/members`,
    ),
  markConversationRead: (id: string) =>
    request<{ ok: boolean; unread_count: number }>(
      `/api/conversations/${encodeURIComponent(id)}/read`,
      { method: "POST" },
    ),
  sendConversation: (
    id: string,
    body: {
      text: string;
      client_msg_id?: string;
      reply_to_message_id?: string;
      mentions?: { id: string; name: string }[];
    },
  ) =>
    request<Message>(`/api/conversations/${encodeURIComponent(id)}/send`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  sendConversationFile: async (id: string, form: FormData): Promise<Message> => {
    const response = await fetch(`/api/conversations/${encodeURIComponent(id)}/file`, {
      method: "POST",
      credentials: "include",
      body: form,
    });
    if (!response.ok) {
      let message = `文件发送失败 (${response.status})`;
      try {
        const body = await response.json();
        if (typeof body.detail === "string") message = body.detail;
      } catch {
        /* ignore */
      }
      throw new ApiError(response.status, message);
    }
    return (await response.json()) as Message;
  },
  startConversation: (body: {
    platform: Platform;
    contact_id?: string;
    handle?: string;
    display_name?: string;
    text: string;
    client_msg_id?: string;
  }) =>
    request<StartConversationResponse>("/api/conversations/start", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  syncContacts: (platform: Platform = "feishu") =>
    request<{
      synced: number;
      /** Newly created contacts. Absent on platforms that do not split (yet). */
      created?: number;
      /** Directory rows that already existed and were only refreshed. */
      updated?: number;
      skipped: number;
      total: number;
    }>(`/api/contacts/sync?platform=${platform}`, { method: "POST" }),

  tasks: (params: { status?: string; platform?: string; q?: string } = {}) => {
    const query = new URLSearchParams();
    if (params.status && params.status !== "all") query.set("status", params.status);
    if (params.platform) query.set("platform", params.platform);
    if (params.q) query.set("q", params.q);
    return request<TaskList>(`/api/tasks?${query.toString()}`);
  },
  task: (id: string) => request<Task>(`/api/tasks/${id}`),
  /** 把仅本地的待办补传到原平台（飞书/钉钉），返回更新后的任务。 */
  syncTask: (id: string) =>
    request<Task>(`/api/tasks/${encodeURIComponent(id)}/sync`, { method: "POST" }),
  /**
   * 到期提醒轮询。后端口径：status=open 且 remind_at <= now 且 reminded_at /
   * remind_dismissed_at 均为 NULL。**GET 无副作用**（不会写 reminded_at），
   * 所以可以按固定间隔放心轮询。
   */
  taskReminders: () =>
    request<{ now: string; items: TaskReminder[] }>("/api/tasks/reminders"),
  /** 「知道了」：置 reminded_at + remind_dismissed_at，之后不再出现在提醒里。 */
  dismissTaskReminder: (id: string) =>
    request<{ ok: boolean; task: Task }>(
      `/api/tasks/${encodeURIComponent(id)}/reminder/dismiss`,
      { method: "POST" },
    ),
  createTask: (body: {
    source_message_id: string;
    title?: string;
    description?: string;
    assignee_id?: string;
    due_at?: string;
    /** 提前量（分钟）。不传 = 后端默认 30 分钟；显式 null = 不提醒。 */
    remind_before_minutes?: number | null;
    sync_platform?: boolean;
  }) => request<{ task: Task; created: boolean }>("/api/tasks", { method: "POST", body: JSON.stringify(body) }),
  taskAction: (
    id: string,
    body: {
      client_action_id: string;
      reply_text?: string;
      target_status?: TaskStatus;
      action_type?: string;
    },
  ) =>
    request<ActionResponse>(`/api/tasks/${id}/action`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  linkWecom: (id: string, todo_id: string) =>
    request<Task>(`/api/tasks/${id}/wecom-link`, {
      method: "POST",
      body: JSON.stringify({ todo_id }),
    }),
  /**
   * C：消息→待办智能提取。只返回**建议**，绝不建任务；用户确认后仍需走 `createTask`。
   * 后端保证任何 LLM 失败都降级为 regex 并返回 200，所以这里不会因模型不可用而抛错。
   */
  taskExtract: (body: { message_id?: string; text?: string }) =>
    request<TaskExtractResult>("/api/tasks/extract", {
      method: "POST",
      body: JSON.stringify(body),
    }),

  /**
   * A：跨平台人物统一视图。注意返回里的 `coverage` 必须展示，
   * 它说明有多少入站消息因平台身份未命中而无法归属到人。
   */
  people: (params: { q?: string; platform?: Platform; limit?: number; offset?: number } = {}) => {
    const query = new URLSearchParams();
    if (params.q) query.set("q", params.q);
    if (params.platform) query.set("platform", params.platform);
    if (params.limit !== undefined) query.set("limit", String(params.limit));
    if (params.offset !== undefined) query.set("offset", String(params.offset));
    const suffix = query.toString();
    return request<PeoplePage>(`/api/people${suffix ? `?${suffix}` : ""}`);
  },
  peopleDetail: (
    id: string,
    params: {
      message_limit?: number;
      message_offset?: number;
      task_limit?: number;
      task_offset?: number;
      file_limit?: number;
      file_offset?: number;
    } = {},
  ) => {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined) query.set(key, String(value));
    }
    const suffix = query.toString();
    return request<PersonDetail>(
      `/api/people/${encodeURIComponent(id)}${suffix ? `?${suffix}` : ""}`,
    );
  },

  files: (params: { q?: string; platform?: string; recent?: boolean } = {}) => {
    const query = new URLSearchParams();
    if (params.q) query.set("q", params.q);
    if (params.platform) query.set("platform", params.platform);
    if (params.recent) query.set("recent", "true");
    return request<{ items: FileItem[] }>(`/api/files?${query.toString()}`);
  },
  openFile: (id: string) => request<FileOpenResponse>(`/api/files/${id}/open`, { method: "POST" }),

  contacts: (params: { q?: string; platform?: string } = {}) => {
    const query = new URLSearchParams();
    if (params.q) query.set("q", params.q);
    if (params.platform) query.set("platform", params.platform);
    return request<{ items: Contact[] }>(`/api/contacts?${query.toString()}`);
  },

  send: (body: {
    platform: Platform;
    to_user_id?: string;
    to_handle?: string;
    text: string;
    client_msg_id?: string;
    reply_to_message_id?: string;
  }) => request<Message>("/api/send", { method: "POST", body: JSON.stringify(body) }),

  sendFile: async (form: FormData): Promise<Message> => {
    const response = await fetch("/api/send/file", {
      method: "POST",
      credentials: "include",
      body: form,
    });
    if (!response.ok) {
      let message = `文件发送失败 (${response.status})`;
      try {
        const body = await response.json();
        if (typeof body.detail === "string") message = body.detail;
      } catch {
        /* ignore */
      }
      throw new ApiError(response.status, message);
    }
    return (await response.json()) as Message;
  },

  overview: () =>
    request<{ messages: number; tasks: number; active_tasks: number; unread: number }>(
      "/api/overview",
    ),
  platformStatus: () =>
    request<{
      platforms: Record<string, { state: string; detail: string }>;
      realtime: Record<string, { state: string; detail: string }>;
      settings?: {
        demo_mode?: boolean;
        multi_user_channels?: boolean;
        wecom_personal_enabled?: boolean;
        /** Official MCP 「消息」 capability: sends as the authorised member. */
        wecom_mcp_enabled?: boolean;
      };
    }>("/api/platforms/status"),
  /**
   * B：跨平台通道健康预检。新端点，与 `/api/platforms/status` 并存（后者键集合
   * 被现有测试锁定，不得扩展）。响应含 `overall` 与三平台 `level/reasons/remediation`。
   */
  platformHealth: () => request<PlatformHealth>("/api/platforms/health"),
  platformConfigs: () => request<{ items: PlatformConfigItem[] }>("/api/platforms/config"),
  savePlatformConfig: (
    platform: Platform,
    body: { enabled: boolean; values: Record<string, string | boolean> },
  ) =>
    request<{
      ok: boolean;
      items: PlatformConfigItem[];
      platforms: Record<string, { state: string; detail: string }>;
    }>(`/api/platforms/${platform}/config`, { method: "PUT", body: JSON.stringify(body) }),
  resetPlatformConfig: (platform: Platform) =>
    request<{
      ok: boolean;
      items: PlatformConfigItem[];
      platforms: Record<string, { state: string; detail: string }>;
    }>(`/api/platforms/${platform}/config`, { method: "DELETE" }),

  autoReplyRules: () =>
    request<{ items: AutoReplyRule[]; enabled: boolean }>("/api/auto-reply/rules"),
  createAutoReplyRule: (body: AutoReplyRuleInput) =>
    request<AutoReplyRule>("/api/auto-reply/rules", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  updateAutoReplyRule: (id: string, body: AutoReplyRuleInput) =>
    request<AutoReplyRule>(`/api/auto-reply/rules/${id}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  deleteAutoReplyRule: (id: string) =>
    request<{ ok: boolean }>(`/api/auto-reply/rules/${id}`, { method: "DELETE" }),
  autoReplyLog: () => request<{ items: AutoReplyLogItem[] }>("/api/auto-reply/log"),
  uploadAutoReplyAsset: async (file: File) => {
    const form = new FormData();
    form.append("file", file);
    const response = await fetch("/api/auto-reply/assets", {
      method: "POST",
      credentials: "include",
      body: form,
    });
    if (!response.ok) {
      let message = `附件上传失败 (${response.status})`;
      try {
        const body = await response.json();
        if (typeof body.detail === "string") message = body.detail;
      } catch {
        /* ignore */
      }
      throw new ApiError(response.status, message);
    }
    return (await response.json()) as AutoReplyAttachment;
  },
  health: () => request<{ status: string; demo_mode: boolean; version: string }>("/api/health"),
  wecomConfig: (url: string) =>
    request<{
      demo?: boolean;
      corp_id: string;
      agent_id: string;
      timestamp: number;
      nonce_str: string;
      signature: string;
    }>(`/api/wecom/jsapi-config?url=${encodeURIComponent(url)}`),
};
