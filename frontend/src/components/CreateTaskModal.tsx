import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { BellRing, CalendarClock, Loader2, Sparkles, Wand2 } from "lucide-react";
import { api } from "../api";
import { useAuth } from "../AuthContext";
import type { Message, Task, TaskExtractResult } from "../types";
import {
  clipText,
  confidenceMeta,
  cn,
  DEFAULT_REMIND_BEFORE_MINUTES,
  degradeReasonText,
  extractSourceLabel,
  formatDateTime,
  platformMetaOf,
  REMIND_OPTIONS,
} from "../utils";
import { useToast } from "../Toast";
import { Modal } from "./Modal";
import { PlatformBadge } from "./Primitives";

/**
 * `datetime-local` 只接受本地时区的 `YYYY-MM-DDTHH:mm`，而后端给的是 UTC ISO 串。
 * 直接塞 ISO 串进 input 会被浏览器判为非法值并清空，所以必须先转本地。
 */
function toLocalInput(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}


export function CreateTaskModal({
  message,
  prefill = null,
  onClose,
  onCreated,
}: {
  message: Message;
  /**
   * C：智能提取的建议（可选）。只用于**预填**表单，用户仍需点「创建待办」确认；
   * 不传时行为与改动前完全一致。
   */
  prefill?: TaskExtractResult | null;
  onClose: () => void;
  onCreated: (task: Task) => void;
}) {
  const { me } = useAuth();
  const toast = useToast();
  const defaultTitle = useMemo(() => {
    // 有智能提取建议时优先用建议标题；否则维持原有行为（截断原文/附件名）。
    if (prefill?.title) return clipText(prefill.title, 120);
    if (message.text.trim()) return clipText(message.text, 60);
    return message.files[0]?.filename || "未命名待办";
  }, [message, prefill]);
  const [title, setTitle] = useState(defaultTitle);
  const [description, setDescription] = useState(message.text);
  const [assigneeId, setAssigneeId] = useState(me?.user.id || "");
  const [due, setDue] = useState(prefill?.due_at ? toLocalInput(prefill.due_at) : "");
  // 提前量默认 30 分钟（用户需求）。只有填了截止时间才有意义，所以没填时选择器禁用。
  const [remindBefore, setRemindBefore] = useState<string>(String(DEFAULT_REMIND_BEFORE_MINUTES));
  const [busy, setBusy] = useState(false);
  const hasDue = Boolean(due);

  const contacts = useQuery({
    queryKey: ["contacts", "all"],
    queryFn: () => api.contacts(),
  });

  const submit = async () => {
    if (!title.trim()) {
      toast.push("请填写待办标题", "error");
      return;
    }
    setBusy(true);
    try {
      // 只有真的设了截止时间才谈提前量：没截止时间就没有「提醒」这回事，
      // 显式传 null 表示不提醒（也让后端不必自己补默认值）。
      const remindBeforeMinutes = hasDue ? (remindBefore === "" ? null : Number(remindBefore)) : null;
      const response = await api.createTask({
        source_message_id: message.id,
        title: title.trim(),
        description: description.trim() || undefined,
        assignee_id: assigneeId || undefined,
        due_at: due ? new Date(due).toISOString() : undefined,
        remind_before_minutes: remindBeforeMinutes,
        // 飞书/钉钉：创建待办的同时一定在原平台也建一条（后端不再视为可选项）；
        // 企微服务端没有建待办接口，由后端按平台能力记为本地待办。
      });
      if (response.created) {
        const links = response.task.links || [];
        if (links.length > 0) {
          toast.push(`待办已创建，并已同步到${platformMetaOf(links[0].platform as Message["platform"]).label}`, "success");
        } else if (response.task.sync_state === "failed") {
          toast.push(`待办已创建，但同步到原平台失败：${response.task.sync_error || "未知错误"}`, "error");
        } else {
          toast.push("待办已创建（仅本地）", "success");
        }
      } else {
        toast.push("该消息已关联待办", "success");
      }
      onCreated(response.task);
      onClose();
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "创建待办失败", "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      title="转为待办"
      subtitle={`来源：${platformMetaOf(message.platform).label} · ${message.sender_name} · ${formatDateTime(message.created_at)}`}
      footer={
        <>
          <button className="button ghost" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button className="button primary" onClick={() => void submit()} disabled={busy}>
            {busy ? <Loader2 size={15} className="spin" /> : <Sparkles size={15} />}
            创建待办
          </button>
        </>
      }
    >
      <div className="source-preview">
        <div className="source-preview-head">
          <PlatformBadge platform={message.platform} compact />
          <span>原消息</span>
        </div>
        <p>{message.text || message.files.map((file) => file.filename).join("、")}</p>
      </div>

      {prefill?.title && (
        <div
          className={cn(
            "extract-prefill-note",
            confidenceMeta(prefill.confidence).tone,
          )}
        >
          <Wand2 size={13} />
          <div>
            <strong>
              {extractSourceLabel(prefill.source)} · {confidenceMeta(prefill.confidence).label}{" "}
              {Math.round(prefill.confidence * 100)}%
            </strong>
            <p>
              标题已按建议预填，请核对后再创建。
              {prefill.due_hint
                ? prefill.due_at
                  ? `截止提示「${prefill.due_hint}」已换算为日期 ${prefill.due_at}，已填入下方截止时间。`
                  : `识别到的截止提示：${prefill.due_hint}（无法确定具体日期，请手动选择）。`
                : ""}
              {degradeReasonText(prefill.degraded_reason)}
            </p>
            {prefill.confidence < 0.5 && (
              <p className="extract-prefill-warn">
                置信度偏低，建议手动改写标题后再创建。
              </p>
            )}
          </div>
        </div>
      )}

      <label className="field">
        <span>标题</span>
        <input value={title} onChange={(event) => setTitle(event.target.value)} maxLength={120} autoFocus />
      </label>

      <label className="field">
        <span>描述</span>
        <textarea
          value={description}
          onChange={(event) => setDescription(event.target.value)}
          rows={4}
          placeholder="补充处理要求、验收标准…"
        />
      </label>

      <div className="field-row">
        <label className="field">
          <span>负责人</span>
          <select value={assigneeId} onChange={(event) => setAssigneeId(event.target.value)}>
            {me && <option value={me.user.id}>{me.user.display_name}（我）</option>}
            {(contacts.data?.items || [])
              .filter((contact) => contact.id !== me?.user.id)
              .map((contact) => (
                <option value={contact.id} key={contact.id}>
                  {contact.display_name}
                </option>
              ))}
          </select>
        </label>
        <label className="field">
          <span>
            <CalendarClock size={13} /> 截止时间
          </span>
          <input type="datetime-local" value={due} onChange={(event) => setDue(event.target.value)} />
        </label>
      </div>

      {/*
        提前提醒：**仅当设置了截止时间时**才出现（没有截止时间就无所谓提前量）。
        默认「提前 30 分钟」，可在下拉里改为 5 分钟 / 1 小时 / 1 天，或选「不提醒」。
      */}
      {hasDue ? (
        <label className="field task-remind-field">
          <span>
            <BellRing size={13} /> 提前提醒
          </span>
          <select value={remindBefore} onChange={(event) => setRemindBefore(event.target.value)}>
            {REMIND_OPTIONS.map((option) => (
              <option value={option.value === null ? "" : String(option.value)} key={option.label}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
      ) : (
        <p className="task-remind-hint">
          <BellRing size={12} />
          设置截止时间后，可在这里选择提前多久提醒（默认提前 30 分钟）。
        </p>
      )}

      <p className="field-hint task-sync-note">
        {message.platform === "wecom"
          ? "企微服务端没有创建待办接口：先创建本地待办，再在企微客户端创建并回传 todo_id。"
          : `创建后会在${platformMetaOf(message.platform).label}里同时建一条待办，并保持状态同步。`}
      </p>

      {message.platform === "wecom" && (
        <p className="field-hint">
          企业微信服务端没有创建待办接口。保存后可在任务详情里通过企微 H5 创建并回传 todo_id，或先保留为本地待办。
        </p>
      )}
    </Modal>
  );
}
