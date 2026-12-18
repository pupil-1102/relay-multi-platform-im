import { useEffect, useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, RefreshCw, Search, Send, UserRound } from "lucide-react";
import { api } from "../api";
import { useAuth } from "../AuthContext";
import type { Contact, Platform } from "../types";
import { cn, platformMeta } from "../utils";
import { useToast } from "../Toast";
import { Modal } from "./Modal";
import { Avatar, PlatformBadge } from "./Primitives";

/**
 * Per-platform copy. The backend only validates Feishu receive ids
 * (`_validate_start_handle` returns early for every other platform), so the
 * client must not impose Feishu-shaped rules on DingTalk / WeCom either.
 */
const platformCopy: Record<
  Platform,
  {
    /** Modal subtitle, phrased per platform. */
    subtitle: string;
    /** Placeholder for the manual (external contact) handle input. */
    handlePlaceholder: string;
    /** Helper above the manual handle input. */
    manualHint: string;
    /** Hint shown while a manual handle is typed (optional). */
    typingHint: string;
    /** Empty-state explanation for the contact list. */
    emptyHint: string;
  }
> = {
  feishu: {
    subtitle: "以你本人的飞书身份，发起 1:1 私聊",
    handlePlaceholder: "ou_xxx、name@example.com 或 11 位手机号",
    manualHint: "手机号/邮箱仅能解析本企业通讯录用户；外部联系人请填飞书 open_id",
    typingHint: "手机号/邮箱会先在飞书通讯录解析；外部联系人查不到时请改用 open_id。",
    emptyHint:
      "请让企业管理员把联系人加入应用可用范围，或配置飞书通讯录数据权限后点击「同步通讯录」。",
  },
  dingtalk: {
    subtitle: "以你本人的钉钉身份，发起 1:1 私聊",
    handlePlaceholder: "钉钉 userId 或会话 ID",
    manualHint: "外部联系人请填对方钉钉 userId；填写显示名称可自动解析已有会话",
    typingHint: "钉钉会按此标识或上面的显示名称查找会话后发送。",
    emptyHint:
      "请先在「平台配置」页完成钉钉 dws 扫码授权，并让管理员把联系人纳入通讯录可见范围后点击「同步通讯录」。",
  },
  wecom: {
    subtitle: "以你本人的企业微信身份，发起 1:1 私聊",
    handlePlaceholder: "企业微信用户 ID",
    manualHint: "外部联系人请填对方企业微信用户 ID",
    typingHint: "企业微信会按此标识查找会话后发送。",
    emptyHint: "请确认企业微信通道连接正常后点击「同步通讯录」。",
  },
};

function manualHandleError(platform: Platform, value: string): string {
  const handle = value.trim();
  // Only Feishu has a shape requirement on the backend; leave the rest to it.
  if (!handle || platform !== "feishu") return "";
  const digits = handle.replace(/\D/g, "");
  const valid =
    (handle.startsWith("ou_") && handle.length > 8) ||
    (handle.startsWith("oc_") && handle.length > 8) ||
    (handle.includes("@") && handle.split("@").pop()?.includes(".")) ||
    (digits.length === 11 && digits.startsWith("1"));
  if (valid) return "";
  return "飞书请填写 ou_ 开头的 open_id、邮箱或 11 位手机号";
}


export function StartConversationModal({
  onClose,
  onStarted,
}: {
  onClose: () => void;
  onStarted: (conversationId: string) => void;
}) {
  const { me } = useAuth();
  const toast = useToast();
  const queryClient = useQueryClient();
  const [platform, setPlatform] = useState<Platform>("feishu");
  const [q, setQ] = useState("");
  const [contactId, setContactId] = useState("");
  const [manualOpenId, setManualOpenId] = useState("");
  const [manualName, setManualName] = useState("");
  // P3-2：不再预填「你好，我是管理员。」，首条消息由用户自己输入（placeholder 引导）；
  // 空文本在提交与按钮禁用两处都被拦截，不会发出空消息。
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [formError, setFormError] = useState("");

  const contacts = useQuery({
    queryKey: ["contacts", "start-chat"],
    queryFn: () => api.contacts(),
  });

  const options = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return (contacts.data?.items || []).filter((contact) => {
      if (contact.id === me?.user.id) return false;
      if (!contact.platforms.some((item) => item.platform === platform)) return false;
      if (!needle) return true;
      return `${contact.display_name} ${contact.email || ""}`.toLowerCase().includes(needle);
    });
  }, [contacts.data, me?.user.id, platform, q]);

  useEffect(() => {
    if (options.some((contact) => contact.id === contactId)) return;
    setContactId(options[0]?.id || "");
  }, [contactId, options]);

  const selected = options.find((contact) => contact.id === contactId) || null;
  const selectedHandle = selected?.platforms.find((item) => item.platform === platform)?.handle;
  const manualError = manualHandleError(platform, manualOpenId);
  const copy = platformCopy[platform];

  const sync = async () => {
    setSyncing(true);
    try {
      const result = await api.syncContacts(platform);
      await queryClient.invalidateQueries({ queryKey: ["contacts"] });
      // Say what actually changed. The old toast printed the number of directory
      // rows processed, so a second sync of unchanged data still claimed
      // "已同步 N 位联系人" while the list stayed the same.
      const created = result.created ?? 0;
      const updated = result.updated ?? 0;
      if (created > 0) {
        const extra = updated > 0 ? `，另有 ${updated} 位已存在并更新` : "";
        toast.push(`新增 ${created} 位联系人${extra}`, "success");
      } else if (updated > 0) {
        toast.push(
          `没有新增联系人：通讯录里的 ${updated} 位已经在列表里了（已刷新其资料）`,
          "info",
        );
      } else {
        toast.push("没有同步到联系人，请检查通讯录权限范围", "info");
      }
    } catch (error) {
      toast.push(error instanceof Error ? error.message : "同步联系人失败", "error");
    } finally {
      setSyncing(false);
    }
  };

  const submit = async () => {
    const manual = manualOpenId.trim();
    if (manualError) {
      toast.push(manualError, "error");
      return;
    }
    setFormError("");
    if (!selected && !manual) {
      toast.push("请选择联系人或填写外部联系人 open_id", "error");
      return;
    }
    if (!text.trim()) {
      toast.push("请填写首条消息", "error");
      return;
    }
    setBusy(true);
    try {
      const response = await api.startConversation({
        platform,
        contact_id: manual ? undefined : selected?.id,
        handle: manual || undefined,
        display_name: manual ? manualName.trim() || "外部联系人" : undefined,
        text: text.trim(),
        client_msg_id: `start-chat-${Date.now()}-${Math.random().toString(16).slice(2)}`,
      });
      toast.push("已发起私聊", "success");
      onStarted(response.conversation_id);
    } catch (error) {
      const message = error instanceof Error ? error.message : "发起私聊失败";
      setFormError(message);
      toast.push(message, "error");
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onClose={onClose}
      title="发起会话"
      subtitle={copy.subtitle}
      wide
      footer={
        <>
          <button className="button ghost" onClick={onClose} disabled={busy}>
            取消
          </button>
          <button
            className="button primary"
            onClick={() => void submit()}
            disabled={busy || (!selected && !manualOpenId.trim()) || !text.trim() || Boolean(manualError)}
          >
            {busy ? <Loader2 size={15} className="spin" /> : <Send size={15} />}
            发起私聊
          </button>
        </>
      }
    >
      <div className="start-chat-platforms">
        {(Object.keys(platformMeta) as Platform[]).map((item) => (
          <button
            key={item}
            className={cn("platform-tab", platform === item && "active")}
            onClick={() => {
              setPlatform(item);
              setContactId("");
              setManualOpenId("");
              setFormError("");
            }}
            style={platform === item ? { color: platformMeta[item].color, borderColor: platformMeta[item].color } : undefined}
          >
            <span className="platform-dot" style={{ background: platformMeta[item].color }} />
            {platformMeta[item].label}
          </button>
        ))}
      </div>

      <div className="start-chat-toolbar">
        <label className="search-input">
          <Search size={14} />
          <input value={q} onChange={(event) => setQ(event.target.value)} placeholder="搜索联系人" />
        </label>
        <button className="button secondary small" onClick={() => void sync()} disabled={syncing}>
          {syncing ? <Loader2 size={14} className="spin" /> : <RefreshCw size={14} />}
          同步通讯录
        </button>
      </div>

      <div className="start-chat-list">
        {contacts.isLoading && (
          <div className="list-loading">
            <Loader2 size={16} className="spin" /> 正在加载联系人…
          </div>
        )}
        {!contacts.isLoading && options.length === 0 && (
          <div className="start-chat-empty">
            <UserRound size={22} />
            <strong>没有可选联系人</strong>
            <span>{copy.emptyHint}</span>
          </div>
        )}
        {options.map((contact: Contact) => {
          const handle = contact.platforms.find((item) => item.platform === platform)?.handle;
          return (
            <button
              key={contact.id}
              className={cn("start-chat-contact", contact.id === contactId && "active")}
              onClick={() => setContactId(contact.id)}
            >
              <Avatar name={contact.display_name} size={38} />
              <span className="start-chat-contact-main">
                <strong>{contact.display_name}</strong>
                <span>{handle || contact.email || "未绑定平台账号"}</span>
              </span>
              {contact.id === contactId && <span className="start-chat-check">已选择</span>}
            </button>
          );
        })}
      </div>

      <div className="start-chat-manual">
        <div className="start-chat-manual-head">
          <strong>外部联系人</strong>
          <span>{copy.manualHint}</span>
        </div>
        <div className="start-chat-manual-fields">
          <input
            value={manualOpenId}
            onChange={(event) => {
              setManualOpenId(event.target.value);
              setFormError("");
            }}
            placeholder={copy.handlePlaceholder}
            aria-label={`外部联系人标识（${platformMeta[platform].label}）`}
          />
          <input
            value={manualName}
            onChange={(event) => setManualName(event.target.value)}
            placeholder="显示名称（可选）"
            aria-label="外部联系人显示名称"
          />
        </div>
        {manualError && <p className="start-chat-error">{manualError}</p>}
        {!manualError && manualOpenId.trim() && (
          <p className="start-chat-hint">{copy.typingHint}</p>
        )}
      </div>

      <label className="field start-chat-message">
        <span>首条消息</span>
        <textarea
          value={text}
          onChange={(event) => setText(event.target.value)}
          rows={3}
          placeholder="输入第一条消息，发送后会话会出现在左侧列表"
        />
      </label>

      {formError && <p className="start-chat-error start-chat-submit-error">{formError}</p>}

      {selected && selectedHandle && (
        <p className="start-chat-hint">
          将以你的身份通过 <PlatformBadge platform={platform} compact /> 给 <strong>{selected.display_name}</strong> 发私聊。
        </p>
      )}
    </Modal>
  );
}
