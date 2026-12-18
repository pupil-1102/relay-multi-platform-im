import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Loader2, Search, UserRound, Users } from "lucide-react";
import { api } from "../api";
import type { Platform } from "../types";
import { cn, formatDateTime, personDisplayName, platformMeta } from "../utils";
import { Avatar, EmptyState, PlatformBadge } from "../components/Primitives";
import { CoverageNotice, PersonDrawer } from "../components/PersonDrawer";

export function PeoplePage() {
  const [q, setQ] = useState("");
  const [platform, setPlatform] = useState<"" | Platform>("");
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const peopleQuery = useQuery({
    queryKey: ["people", q, platform],
    queryFn: () =>
      api.people({
        q: q.trim() || undefined,
        platform: platform || undefined,
        limit: 50,
      }),
  });

  const items = peopleQuery.data?.items || [];
  const coverage = peopleQuery.data?.coverage;
  const selected = items.find((person) => person.id === selectedId) || null;

  return (
    <div className="page people-page">
      <header className="page-head">
        <div>
          <div className="eyebrow-row">
            <span className="eyebrow">PEOPLE</span>
            <span className="live-pill">
              <Users size={12} /> {peopleQuery.data?.total ?? 0} 位联系人
            </span>
          </div>
          <h1>人物</h1>
          <p>
            同一个人在不同平台的身份会合并到一张卡片里，点开可以查看他在
            {Object.values(platformMeta)
              .map((meta) => meta.label)
              .join("、")}
            的往来消息、待办与文件。
          </p>
        </div>
      </header>

      {coverage && <CoverageNotice coverage={coverage} />}

      <div className="people-toolbar">
        <div className="conversation-chips">
          <button
            className={cn("conversation-chip", platform === "" && "active")}
            onClick={() => setPlatform("")}
          >
            全部平台
          </button>
          {(Object.keys(platformMeta) as Platform[]).map((item) => (
            <button
              key={item}
              className={cn("conversation-chip", platform === item && "active")}
              onClick={() => setPlatform(item)}
            >
              <span className="platform-dot" style={{ background: platformMeta[item].color }} />
              {platformMeta[item].label}
            </button>
          ))}
        </div>
        <label className="search-input small">
          <Search size={14} />
          <input
            value={q}
            onChange={(event) => setQ(event.target.value)}
            placeholder="搜索姓名、邮箱或平台句柄"
          />
          {q && <button onClick={() => setQ("")}>✕</button>}
        </label>
      </div>

      {peopleQuery.isLoading && (
        <div className="list-loading card">
          <Loader2 className="spin" size={18} /> 正在加载联系人…
        </div>
      )}

      {peopleQuery.isError && (
        <div className="list-error card">加载失败：{(peopleQuery.error as Error).message}</div>
      )}

      {!peopleQuery.isLoading && !peopleQuery.isError && items.length === 0 && (
        <div className="card">
          <EmptyState
            title={q.trim() ? `没有找到匹配「${q.trim()}」的联系人` : platform ? "该平台下还没有联系人" : "还没有联系人"}
            description={
              q.trim()
                ? "换个姓名、邮箱或平台句柄再试试，或清除搜索查看全部联系人。"
                : "只有当消息的发送方平台句柄命中已知身份时，才会归到某个人名下。可以先在平台配置里同步通讯录。"
            }
            icon={<UserRound size={26} />}
            action={
              q.trim() || platform ? (
                <button
                  className="button secondary small"
                  onClick={() => {
                    setQ("");
                    setPlatform("");
                  }}
                >
                  清除搜索与筛选
                </button>
              ) : undefined
            }
          />
        </div>
      )}

      <div className="people-grid">
        {items.map((person) => {
          const name = personDisplayName(person);
          return (
            <button
              className="person-card card"
              key={person.id}
              onClick={() => setSelectedId(person.id)}
            >
              <div className="person-card-head">
                <Avatar name={name} size={40} />
                <div className="person-card-title">
                  <strong>{name}</strong>
                  <span>{person.email || "未填写邮箱"}</span>
                </div>
                <span className="person-card-count">{person.platform_count} 平台</span>
              </div>

              <div className="person-card-identities">
                {person.identities.length === 0 && (
                  <span className="muted-text">无平台身份</span>
                )}
                {person.identities.map((identity) => (
                  <span
                    className="person-identity-chip"
                    key={`${identity.platform}-${identity.platform_user_id}`}
                    style={{
                      color: platformMeta[identity.platform]?.color,
                      background: platformMeta[identity.platform]?.soft,
                    }}
                    title={identity.platform_user_id}
                  >
                    {platformMeta[identity.platform]?.label || identity.platform}
                  </span>
                ))}
              </div>

              <div className="person-card-stats">
                <span>
                  <strong>{person.stats.sent_inbound}</strong> 条消息
                </span>
                <span>
                  <strong>{person.stats.open_tasks_assigned}</strong> 个待办
                </span>
                <span>
                  <strong>{person.stats.files_sent}</strong> 个文件
                </span>
              </div>

              <div className="person-card-foot">
                {person.last_contact_at ? `最近联系 ${formatDateTime(person.last_contact_at)}` : "暂无联系记录"}
              </div>
            </button>
          );
        })}
      </div>

      {selected && <PersonDrawer person={selected} onClose={() => setSelectedId(null)} />}
    </div>
  );
}
