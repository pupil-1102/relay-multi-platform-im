import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  AlertTriangle,
  CheckSquare,
  FileText,
  Loader2,
  MessageSquare,
  RefreshCw,
  X,
} from "lucide-react";
import { api } from "../api";
import type { PeopleCoverage, Person, PersonMessageItem } from "../types";
import { cn, formatBytes, formatDateTime, formatTime, personDisplayName, platformMeta } from "../utils";
import { PlatformBadge } from "./Primitives";

/**
 * A：人物统一视图的详情抽屉。
 *
 * 核心要求（契约 §A.0 / §A.3）：消息能否归属到「人」取决于发送方平台句柄是否命中
 * `platform_accounts`，所以这里**必须**显式展示覆盖率，把「无法归属」的消息条数
 * 摆在用户眼前，不允许显示成「这就是全部」。
 */

/** 覆盖率提示条。可复用于列表页与抽屉，保证两处口径文案一致。 */
export function CoverageNotice({
  coverage,
  compact = false,
}: {
  coverage: PeopleCoverage | null | undefined;
  compact?: boolean;
}) {
  if (!coverage) return null;
  const ratio = Math.round((coverage.ratio || 0) * 1000) / 10;
  // 后端新增的 human/bot 拆分（旧后端不返回 → 全部 undefined，走下方旧口径）。
  const hasSplit =
    typeof coverage.human_total === "number" &&
    typeof coverage.human_linked === "number" &&
    typeof coverage.bot_total === "number";
  if (hasSplit) {
    const humanTotal = coverage.human_total as number;
    const humanLinked = coverage.human_linked as number;
    const botTotal = coverage.bot_total as number;
    const humanUnlinked = Math.max(humanTotal - humanLinked, 0);
    // 优先用后端算好的 human_ratio；缺失时用同口径现算，避免 NaN。
    const humanRatio =
      typeof coverage.human_ratio === "number"
        ? coverage.human_ratio
        : humanTotal
          ? humanLinked / humanTotal
          : 0;
    const humanPct = Math.round(humanRatio * 1000) / 10;
    return (
      <div className={cn("coverage-notice", compact && "compact")}>
        <AlertTriangle size={13} />
        <span>
          共 <strong>{coverage.inbound_total}</strong> 条入站消息：
          {humanTotal > 0 ? (
            <>
              人类发送方已归属 <strong>{humanLinked}</strong> / {humanTotal} 条（{humanPct}%）
              {humanUnlinked > 0 ? (
                <>
                  ，另有 <strong>{humanUnlinked}</strong> 条人类消息无法归属到人
                  <em>（发送方平台句柄未匹配到已知身份）</em>
                </>
              ) : (
                "，人类消息已全部归属"
              )}
            </>
          ) : (
            "没有来自人类发送方的入站消息"
          )}
          {botTotal > 0 ? (
            <>
              ；机器人/应用消息 <strong>{botTotal}</strong> 条无需归属
              <em>（应用/机器人身份不能归属到人，不计入人工归属）</em>
            </>
          ) : null}
        </span>
      </div>
    );
  }
  return (
    <div className={cn("coverage-notice", compact && "compact")}>
      <AlertTriangle size={13} />
      <span>
        已归属 <strong>{coverage.inbound_linked}</strong> / {coverage.inbound_total} 条入站消息（
        {ratio}%）
        {coverage.unlinked_count > 0 ? (
          <>
            ，另有 <strong>{coverage.unlinked_count}</strong> 条消息无法归属到人
            <em>（发送方平台句柄未匹配到已知身份）</em>
          </>
        ) : (
          "，全部入站消息均已归属"
        )}
      </span>
    </div>
  );
}

function MessageRow({ message }: { message: PersonMessageItem }) {
  const outbound = message.direction === "outbound";
  // Optional chain: a platform string this build does not know (a newer backend,
  // a legacy row) must degrade to a neutral dot instead of crashing the drawer.
  const tone = platformMeta[message.platform]?.color || "#94a3b8";
  return (
    <div className="person-message-row">
      <span className="person-message-dot" style={{ background: tone }} />
      <div className="person-message-main">
        <div className="person-message-meta">
          <PlatformBadge platform={message.platform} compact />
          <span className="person-message-dir">{outbound ? "我发出" : "对方发来"}</span>
          <span className="person-message-time">{formatTime(message.created_at)}</span>
          {message.file_count > 0 && (
            <span className="person-message-files">
              <FileText size={10} /> {message.file_count}
            </span>
          )}
        </div>
        <p className="person-message-text">{message.text || "（附件消息）"}</p>
      </div>
    </div>
  );
}

export function PersonDrawer({ person, onClose }: { person: Person; onClose: () => void }) {
  const [tab, setTab] = useState<"messages" | "tasks" | "files">("messages");

  const detail = useQuery({
    queryKey: ["person-detail", person.id],
    queryFn: () => api.peopleDetail(person.id),
  });

  const data = detail.data;
  const displayName = personDisplayName(person);

  return (
    <div className="drawer-overlay" onMouseDown={onClose}>
      <aside className="drawer person-drawer" onMouseDown={(event) => event.stopPropagation()}>
        <header className="drawer-head">
          <div>
            <div className="drawer-eyebrow">
              <span className="person-platform-count">{person.platform_count} 个平台身份</span>
            </div>
            <h2>{displayName}</h2>
            <p className="drawer-sub">
              {person.email ? `${person.email} · ` : ""}
              最近联系 {person.last_contact_at ? formatDateTime(person.last_contact_at) : "无记录"}
            </p>
          </div>
          <div className="person-drawer-actions">
            <button
              className="icon-button"
              onClick={() => void detail.refetch()}
              title="刷新"
              disabled={detail.isFetching}
            >
              {detail.isFetching ? <Loader2 size={16} className="spin" /> : <RefreshCw size={16} />}
            </button>
            <button className="icon-button" onClick={onClose} aria-label="关闭">
              <X size={18} />
            </button>
          </div>
        </header>

        <div className="drawer-body">
          {detail.isError && (
            <div className="inline-warning">
              加载人物详情失败：{(detail.error as Error).message}
            </div>
          )}

          <div className="drawer-section">
            <h3>平台身份</h3>
            {person.identities.length === 0 ? (
              <p className="muted-text">
                该联系人还没有绑定任何平台身份，因此无法跨平台关联消息。
              </p>
            ) : (
              <div className="identity-list">
                {person.identities.map((identity) => (
                  <div className="identity-row" key={`${identity.platform}-${identity.platform_user_id}`}>
                    <span
                      className="platform-dot"
                      style={{ background: platformMeta[identity.platform]?.color || "#94a3b8" }}
                    />
                    <span className="identity-platform">{platformMeta[identity.platform]?.label || identity.platform}</span>
                    <span className="identity-name">{identity.display_name || "—"}</span>
                    <span className="identity-handle">{identity.platform_user_id}</span>
                    <span className={cn("identity-state", identity.status === "connected" ? "on" : "off")}>
                      {identity.status === "connected" ? "已连接" : identity.status}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="drawer-section">
            <h3>覆盖情况</h3>
            <CoverageNotice coverage={data?.coverage} compact />
            <p className="field-hint">
              覆盖率按「入站消息」统计，并以「人类发送方」为分母单列归属率：来自机器人/应用身份的消息不计入人工归属。未归属的消息仍可在会话页查看原文，但无法自动归到这个人的名下。
            </p>
          </div>

          <div className="person-stats">
            <div className="person-stat">
              <MessageSquare size={14} />
              <span>发送消息</span>
              <strong>{person.stats.sent_inbound}</strong>
            </div>
            <div className="person-stat">
              <CheckSquare size={14} />
              <span>进行中待办</span>
              <strong>{person.stats.open_tasks_assigned}</strong>
            </div>
            <div className="person-stat">
              <FileText size={14} />
              <span>发送文件</span>
              <strong>{person.stats.files_sent}</strong>
            </div>
          </div>

          <div className="tabs person-tabs">
            <button className={cn("tab", tab === "messages" && "active")} onClick={() => setTab("messages")}>
              往来消息
              {data && <span>{data.messages.total}</span>}
            </button>
            <button className={cn("tab", tab === "tasks" && "active")} onClick={() => setTab("tasks")}>
              相关待办
              {data && <span>{data.tasks.total}</span>}
            </button>
            <button className={cn("tab", tab === "files" && "active")} onClick={() => setTab("files")}>
              相关文件
              {data && <span>{data.files.total}</span>}
            </button>
          </div>

          {detail.isLoading && (
            <div className="list-loading">
              <Loader2 className="spin" size={16} /> 正在加载…
            </div>
          )}

          {data && tab === "messages" && (
            <div className="person-list">
              {data.messages.items.length === 0 && (
                <p className="muted-text">暂无该人的往来消息（也可能这些消息无法归属到人）。</p>
              )}
              {data.messages.items.map((message) => (
                <MessageRow message={message} key={message.id} />
              ))}
              {data.messages.total > data.messages.items.length && (
                <p className="field-hint">
                  仅显示最近 {data.messages.items.length} 条，共 {data.messages.total} 条。
                </p>
              )}
            </div>
          )}

          {data && tab === "tasks" && (
            <div className="person-list">
              {data.tasks.items.length === 0 && <p className="muted-text">暂无与该人相关的待办。</p>}
              {data.tasks.items.map((task) => (
                <div className="person-task-row" key={task.id}>
                  <span className="person-task-title">{task.title}</span>
                  <span className={cn("person-task-status", task.status)}>
                    {task.status === "done" ? "已完成" : task.status === "in_progress" ? "进行中" : "待处理"}
                  </span>
                  {task.source_platform && <PlatformBadge platform={task.source_platform} compact />}
                  <span className="person-task-meta">
                    {task.due_at ? `截止 ${formatDateTime(task.due_at)}` : formatDateTime(task.created_at)}
                  </span>
                </div>
              ))}
            </div>
          )}

          {data && tab === "files" && (
            <div className="person-list">
              {data.files.items.length === 0 && <p className="muted-text">暂无该人发送的文件。</p>}
              {data.files.items.map((file) => (
                <div className="person-file-row" key={file.id}>
                  <FileText size={14} />
                  <span className="person-file-name">{file.filename}</span>
                  <span className="person-file-size">{formatBytes(file.size_bytes)}</span>
                  <PlatformBadge platform={file.platform} compact />
                  <span className="person-file-time">{formatDateTime(file.created_at)}</span>
                </div>
              ))}
              {data.files.total > data.files.items.length && (
                <p className="field-hint">
                  仅显示 {data.files.items.length} 个，共 {data.files.total} 个。
                </p>
              )}
            </div>
          )}
        </div>
      </aside>
    </div>
  );
}
