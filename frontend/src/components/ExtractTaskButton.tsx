import { useState } from "react";
import { createPortal } from "react-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Loader2, Sparkles, Wand2 } from "lucide-react";
import { api } from "../api";
import { useToast } from "../Toast";
import type { Message, Task, TaskExtractResult } from "../types";
import { cn, confidenceMeta, degradeReasonText, extractSourceLabel } from "../utils";
import { CreateTaskModal } from "./CreateTaskModal";

/**
 * C：消息→待办智能提取入口。
 *
 * 关键约束（契约 §C.0 / §C.2）：
 * - 只产出**建议**：拿到结果后打开 `CreateTaskModal` 预填，用户点「创建待办」才算落库。
 *   本组件绝不调用 `api.createTask`，写入路径始终是用户确认后的现有 `POST /api/tasks`。
 * - 后端保证任何 LLM 失败都降级为 regex 并返回 200，所以这里不为「模型不可用」设计
 *   失败态；会失败的只有鉴权/参数/源消息不存在。
 * - 必须显示 `source`（LLM 还是正则降级）与 `confidence`，低置信度要有视觉提示。
 */

interface Props {
  message: Message;
  /** 紧凑模式：只渲染按钮，不渲染结果徽标（用于狭窄的消息操作区）。 */
  compact?: boolean;
}

export function ExtractTaskButton({ message, compact = false }: Props) {
  const toast = useToast();
  const queryClient = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<TaskExtractResult | null>(null);
  const [confirming, setConfirming] = useState(false);

  const run = async () => {
    setBusy(true);
    setResult(null);
    try {
      const data = await api.taskExtract({ message_id: message.id });
      setResult(data);
      if (!data.is_task || !data.title) {
        // 正则/LLM 都判定为非任务：明确告知，不打开弹窗，也不硬造待办。
        toast.push("这条消息看起来不是待办，可以用「转为待办」手动创建", "info");
        return;
      }
      setConfirming(true);
      if (data.source === "regex") {
        toast.push("智能提取已降级为本地正则，请在弹窗里确认后再创建", "info");
      }
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "智能提取失败", "error");
    } finally {
      setBusy(false);
    }
  };

  const onCreated = async (task: Task) => {
    await queryClient.invalidateQueries({ queryKey: ["conversation-messages"] });
    await queryClient.invalidateQueries({ queryKey: ["messages"] });
    await queryClient.invalidateQueries({ queryKey: ["conversations"] });
    await queryClient.invalidateQueries({ queryKey: ["tasks"] });
    await queryClient.invalidateQueries({ queryKey: ["overview"] });
    toast.push(`已创建待办：${task.title}`, "success");
    setConfirming(false);
  };

  const meta = result ? confidenceMeta(result.confidence) : null;

  return (
    <span className={cn("extract-entry", compact && "compact")}>
      <button
        onClick={() => void run()}
        disabled={busy}
        title="用智能提取预填待办标题（不会直接创建，需人工确认）"
      >
        {busy ? <Loader2 size={14} className="spin" /> : <Wand2 size={14} />} 智能提取
      </button>

      {result?.is_task && result.title && meta && (
        <span className={cn("extract-result", meta.tone)}>
          <Sparkles size={10} />
          {extractSourceLabel(result.source)}
          <span className="extract-confidence">
            {meta.label} {Math.round(result.confidence * 100)}%
          </span>
          {result.degraded_reason && (
            <span className="extract-degraded">{degradeReasonText(result.degraded_reason)}</span>
          )}
        </span>
      )}

      {confirming && result && (
        // 用 portal 挂到 body：`.message-actions` 是「悬停才显示」的容器（opacity 0→1），
        // 直接把弹窗渲染在里面会捡到它的透明度并受 `overflow` 裁剪。portal 让弹窗脱离
        // 这个上下文，无论鼠标在哪都稳定显示。
        createPortal(
          <CreateTaskModal
            message={message}
            prefill={result}
            onClose={() => setConfirming(false)}
            onCreated={(task) => void onCreated(task)}
          />,
          document.body,
        )
      )}
    </span>
  );
}
