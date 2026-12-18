export type Platform = "feishu" | "dingtalk" | "wecom";

export interface User {
  id: string;
  display_name: string;
  email: string | null;
  avatar_url: string | null;
}

export interface Account {
  platform: Platform;
  display_name: string;
  status: string;
  platform_user_id: string;
}

export interface AuthMe {
  user: User;
  accounts: Account[];
  demo_mode: boolean;
  dev_login: boolean;
  allow_registration?: boolean;
  has_password?: boolean;
  configured: Record<Platform, boolean>;
}

export interface FileItem {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  platform: Platform;
  message_id: string | null;
  download_status: string;
  created_at: string;
  opened: boolean;
  last_opened_at: string | null;
  open_count: number;
  sender_name?: string | null;
  message_text?: string | null;
}

export type TaskStatus = "open" | "in_progress" | "done";

export interface TaskBrief {
  id: string;
  title: string;
  status: TaskStatus;
  sync_state: string;
  source_platform: Platform | null;
}

export interface Message {
  id: string;
  platform: Platform;
  direction: "inbound" | "outbound";
  text: string;
  content_type: string;
  sender_name: string;
  sender_user_id: string | null;
  platform_chat_id: string | null;
  chat_type: "direct" | "group";
  task_id: string | null;
  auto_reply_rule_id: string | null;
  reply_to_message_id: string | null;
  reply_to_platform_msg_id: string | null;
  delivery_status: string;
  error: string | null;
  /** 出站消息实际走的渠道身份（后端 `message_payload` 附加；旧数据可能没有）。 */
  sender_identity?: string | null;
  /** 兼容字段：部分后端版本把身份标签放在这里。 */
  channel_label?: string | null;
  /** 机读渠道标记（如 wecom_mcp / aibot / ...），用于兜底识别身份。 */
  channel?: string | null;
  created_at: string;
  files: FileItem[];
  task: TaskBrief | null;
}

export interface Conversation {
  id: string;
  platform: Platform;
  platform_chat_id: string;
  chat_type: "direct" | "group";
  title: string;
  last_message: string;
  last_sender_name: string;
  last_at: string;
  message_count: number;
  unread_count: number;
  /**
   * 「不显示」的会话：消息仍然保留，默认不出现在列表里，但用搜索词（q）仍能找回，
   * 也可以按 conversation_id 直接打开继续对话。旧后端不返回该键时为 undefined。
   */
  hidden?: boolean;
}

export interface ConversationPage {
  items: Conversation[];
}

export interface ChatMember {
  id: string;
  name: string;
}

export interface StartConversationResponse {
  message: Message;
  conversation_id: string;
  title: string;
}

export interface TaskLink {
  id: string;
  platform: Platform;
  platform_task_id: string;
  platform_status: string;
  last_synced_at: string | null;
  state: string;
  sync_pending: boolean;
}

export interface SourceMessage {
  id: string;
  platform: Platform;
  text: string;
  sender_name: string;
  chat_type: string;
  created_at: string;
}

export interface Task {
  id: string;
  title: string;
  description: string;
  status: TaskStatus;
  source_platform: Platform | null;
  source_message_id: string | null;
  origin: string;
  assignee_id: string | null;
  assignee_name: string | null;
  due_at: string | null;
  priority: string;
  sync_state: string;
  sync_error: string | null;
  version: number;
  created_at: string;
  updated_at: string;
  closed_at: string | null;
  links: TaskLink[];
  source_message: SourceMessage | null;
  /** 截止提醒：提前量（分钟）。null = 不提醒；旧后端不返回该键时为 undefined。 */
  remind_before_minutes?: number | null;
  /** due_at - remind_before_minutes，由后端落库，前端只读。 */
  remind_at?: string | null;
  reminded_at?: string | null;
  remind_dismissed_at?: string | null;
}

/**
 * 顶部提醒横幅的一条到期任务（`GET /api/tasks/reminders`）。
 * 时间计算全部由后端给出，前端只做展示，避免时区二次换算。
 */
export interface TaskReminder {
  id: string;
  title: string;
  status: TaskStatus;
  source_platform: Platform | null;
  priority: string;
  due_at: string | null;
  remind_at: string;
  remind_before_minutes: number;
  /** 距截止时间分钟数（向下取整），负数表示已逾期。due_at 为空时是 null。 */
  minutes_until_due: number | null;
  is_overdue: boolean;
  /** 已逾期分钟数；未逾期为 0。 */
  overdue_minutes: number;
}

export interface TaskCounts {
  all: number;
  open: number;
  in_progress: number;
  done: number;
  active: number;
}

export interface TaskList {
  items: Task[];
  counts: TaskCounts;
}

export interface Contact {
  id: string;
  display_name: string;
  email: string | null;
  initials: string;
  platforms: { platform: Platform; handle: string; display_name: string }[];
}

export interface PlatformConfigField {
  key: string;
  label: string;
  kind: "text" | "secret" | "bool";
  value: string | boolean;
  placeholder?: string;
  hint?: string;
  secret_set?: boolean;
}

export interface PlatformConfigItem {
  platform: Platform;
  label: string;
  enabled: boolean;
  configured: boolean;
  source: "database" | "environment";
  updated_at: string | null;
  fields: PlatformConfigField[];
}

export interface AutoReplyAttachment {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
}

export interface AutoReplyRule {
  id: string;
  name: string;
  platform: Platform | null;
  match_type: "keyword" | "any";
  keywords: string;
  keyword_list: string[];
  reply_text: string;
  attachment: AutoReplyAttachment | null;
  enabled: boolean;
  priority: number;
  cooldown_seconds: number;
  hit_count: number;
  last_hit_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface AutoReplyLogItem {
  message_id: string;
  rule_id: string | null;
  rule_name: string;
  platform: Platform;
  chat_id: string | null;
  text: string;
  delivery_status: string;
  created_at: string;
}

export interface ActionStep {
  status: string;
  message?: string;
  platform?: string;
  links?: { platform: string; status: string; message?: string }[];
  target?: string;
  message_id?: string;
  platform_msg_id?: string;
}

export interface ActionResponse {
  action: {
    id: string;
    client_action_id: string;
    status: string;
    steps: Record<string, ActionStep>;
  };
  task: Task;
}

export interface FileOpenResponse {
  file: FileItem;
  previewable: boolean;
  content_url: string;
  download_url: string;
}

export interface MessagePage {
  items: Message[];
  next_before: string | null;
}

/* ------------------------------------------------------------------ A. 人物统一视图 */

export interface PersonIdentity {
  platform: Platform;
  platform_user_id: string;
  display_name: string;
  status: string;
}

export interface PersonStats {
  sent_inbound: number;
  received_inbound: number;
  open_tasks_assigned: number;
  files_sent: number;
}

export interface Person {
  id: string;
  display_name: string;
  email: string | null;
  avatar_url: string | null;
  identities: PersonIdentity[];
  platform_count: number;
  stats: PersonStats;
  last_contact_at: string | null;
}

/**
 * 覆盖率口径（见 docs/INNOVATION_ABC_CONTRACT.md §A.1）：
 * 只有 sender_platform_id 命中 platform_accounts 的消息才能归到「人」，
 * 其余消息必须在 UI 上显式暴露为「无法归属」，不得隐藏。
 */
export interface PeopleCoverage {
  inbound_total: number;
  inbound_linked: number;
  unlinked_count: number;
  ratio: number;
  /**
   * 附加拆分（2026-12-15，后端可选下发）：bot/应用身份的消息永远无法归属到人，
   * 不应拉低「人类发送方」的归属率。旧后端不返回这 4 个键时为 undefined，
   * 前端必须回退到上面 4 个旧键的文案，不得显示 NaN。
   */
  bot_total?: number;
  human_total?: number;
  human_linked?: number;
  human_ratio?: number;
}

export interface PeoplePage {
  items: Person[];
  total: number;
  limit: number;
  offset: number;
  coverage: PeopleCoverage;
}

export interface PersonMessageItem {
  id: string;
  platform: Platform;
  direction: "inbound" | "outbound";
  text: string;
  content_type: string;
  chat_type: "direct" | "group";
  sender_name: string;
  created_at: string;
  file_count: number;
}

export interface PersonTaskItem {
  id: string;
  title: string;
  status: TaskStatus;
  origin: string;
  priority: string;
  due_at: string | null;
  source_platform: Platform | null;
  source_message_id: string | null;
  created_at: string;
}

export interface PersonFileItem {
  id: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  platform: Platform;
  message_id: string | null;
  created_at: string;
}

export interface PersonDetail {
  person: Person;
  messages: { items: PersonMessageItem[]; limit: number; offset: number; total: number };
  tasks: { items: PersonTaskItem[]; total: number };
  files: { items: PersonFileItem[]; total: number };
  coverage: PeopleCoverage;
}

/* ------------------------------------------------------------------ B. 通道健康预检 */

export type PlatformHealthLevel = "ok" | "warning" | "error" | "unknown";

export interface PlatformHealthAccount {
  status: string;
  expires_at: string | null;
  expires_in_seconds: number | null;
  needs_reauth: boolean;
}

export interface PlatformHealthDws {
  state: string;
  detail: string;
  checked_at: string;
  cached: boolean;
  age_seconds: number;
}

export interface PlatformRemediation {
  message: string;
  command: string | null;
  url: string | null;
}

export interface PlatformHealthItem {
  channel: string;
  channel_detail: string;
  account: PlatformHealthAccount | null;
  dws: PlatformHealthDws | null;
  level: PlatformHealthLevel;
  reasons: string[];
  remediation: PlatformRemediation;
}

export interface PlatformHealth {
  checked_at: string;
  overall: "ok" | "degraded" | "error" | "unknown";
  /** 三个键永远存在；键名是平台枚举，不要在前端写死平台名 */
  platforms: Record<string, PlatformHealthItem>;
}

/* ------------------------------------------------------------------ C. 消息→待办智能提取 */

export type TaskExtractSource = "llm" | "regex";

export interface TaskExtractResult {
  title: string | null;
  due_hint: string | null;
  due_at: string | null;
  confidence: number;
  source: TaskExtractSource;
  degraded_reason: string | null;
  is_task: boolean;
}

/* ------------------------------------------------------------------ 钉钉双二维码登录 */

/**
 * `GET /api/auth/dingtalk/qr-start` 的响应：与后端 `authorize_url` 参数同构，
 * 全部是**非敏感**字段（OAuth `state` 例外——它只在内存里用，绝不落存储/日志/URL）。
 */
export interface DingTalkQrStart {
  state: string;
  redirect_uri: string;
  client_id: string;
  scope: string;
  response_type: string;
  prompt: string;
}

/**
 * dws 授权流程的五态。`scanned` **只在 dws 真的返回该信号时出现**（dws 的状态机
 * 只有 PENDING/APPROVED/REJECTED/EXPIRED/CANCELLED，没有独立的「已扫码」态），
 * 前端不得用定时器伪造。这里故意用 `string`：后端若返回未知态，前端必须显式报错，
 * 而不是把一个没见过的值悄悄当成 pending。
 */
export type DwsFlowState = "pending" | "scanned" | "success" | "expired" | "failed";

export interface DwsAuthStart {
  /** 不透明句柄，**不是** dws 的 flowId 原值；只用于 status/cancel。 */
  flow_id: string;
  /** 后端生成的 SVG 原文（`<svg …>…</svg>`），不是 data URI、不是 base64。 */
  qr_svg: string;
  expires_in: number;
  poll_interval: number;
  /** 契约 B.2：user_code 不得作为独立字段返回，后端固定给 null 占位。 */
  user_code_hint?: string | null;
}

export interface DwsAuthStatus {
  state: DwsFlowState | string;
  detail: string;
  /** 仅 success 时非空，且必须是 `corpId:userId` 全形式。 */
  profile: string | null;
  /** 剩余秒数（后端对契约 §2.2 的超集，前端用它校正倒计时）。 */
  expires_in?: number | null;
  poll_interval?: number;
}

export interface MessageContext {
  items: Message[];
  target_id: string;
  target_index: number;
}
