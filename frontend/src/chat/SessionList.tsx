import { useState } from "react";
import { date } from "../api";
import type { ConversationSummary } from "../api";
import { LoadError } from "../ui";

export function SessionList({
  sessions,
  loading,
  error,
  onRetry,
  activeId,
  onOpen,
  onRename,
  onDelete,
  collapsed,
}: {
  sessions: ConversationSummary[];
  loading?: boolean;
  /** 会话列表读取失败的原因（批次 3）：列表空时显示错误态 + 重试，而不是「还没有会话记录」 */
  error?: string;
  onRetry?: () => void;
  activeId: string | null;
  onOpen: (id: string) => void;
  onRename: (id: string, title: string) => void;
  onDelete: (id: string) => void;
  collapsed: boolean;
}) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draftTitle, setDraftTitle] = useState("");
  const [confirmId, setConfirmId] = useState<string | null>(null);
  // 会话过滤（批次 3 D11）：任务入口（资料库导入、「问 Agent」等）自动落会话后列表易被淹没，
  // 标题/预览子串即时过滤，无高亮无排序——找会话比管理会话高频。
  const [filter, setFilter] = useState("");
  // 任务会话归组（批次 3）：origin='task' 的会话（资料库导入、「问 Agent」等任务入口创建）折叠到底部
  // 「任务会话」组，默认收起；搜索时两组合并平铺——找会话时分组反而碍事。
  const [taskOpen, setTaskOpen] = useState(false);
  const needle = filter.trim().toLowerCase();
  const matches = (item: ConversationSummary) =>
    item.title.toLowerCase().includes(needle) ||
    (item.preview || "").toLowerCase().includes(needle);
  const visible = needle
    ? sessions.filter(matches)
    : sessions.filter((item) => item.origin !== "task");
  const visibleTask = needle
    ? []
    : sessions.filter((item) => item.origin === "task");

  function submitRename(id: string) {
    const title = draftTitle.trim();
    if (title) onRename(id, title);
    setEditingId(null);
  }

  if (collapsed) return null;
  return (
    <aside className="chat-sessions" aria-label="会话列表">
      {loading && sessions.length === 0 && (
        <p className="chat-sessions-empty" role="status">
          <span className="spinner" aria-hidden="true" />
          正在读取会话记录…
        </p>
      )}
      {!loading && sessions.length === 0 &&
        (error ? (
          <LoadError compact message={error} onRetry={onRetry} />
        ) : (
          <p className="chat-sessions-empty">
            还没有会话记录。发送第一条消息后会自动保存到这里。
          </p>
        ))}
      {sessions.length > 5 && (
        <input
          className="session-filter"
          value={filter}
          onChange={(event) => setFilter(event.target.value)}
          placeholder="过滤会话…"
          maxLength={80}
          aria-label="按标题或预览过滤会话"
        />
      )}
      <ul>
        {visible.map((item) => (
          <li key={item.id} className={item.id === activeId ? "active" : ""}>
            {editingId === item.id ? (
              <div className="session-rename">
                <input
                  value={draftTitle}
                  autoFocus
                  onChange={(event) => setDraftTitle(event.target.value)}
                  onKeyDown={(event) => {
                    if (event.key === "Enter" && !event.nativeEvent.isComposing)
                      submitRename(item.id);
                    if (event.key === "Escape") setEditingId(null);
                  }}
                  maxLength={100}
                />
                <button type="button" onClick={() => submitRename(item.id)}>
                  保存
                </button>
              </div>
            ) : (
              <>
                <button
                  type="button"
                  className="session-item"
                  onClick={() => onOpen(item.id)}
                  title={item.preview || item.title}
                >
                  <span className="session-title">{item.title}</span>
                  <span className="session-meta">
                    {item.message_count} 条 · {date(item.updated_at)}
                  </span>
                </button>
                <div className="session-actions">
                  <button
                    type="button"
                    aria-label="重命名会话"
                    onClick={() => {
                      setEditingId(item.id);
                      setDraftTitle(item.title);
                    }}
                  >
                    改名
                  </button>
                  {confirmId === item.id ? (
                    <button
                      type="button"
                      className="danger"
                      onClick={() => {
                        onDelete(item.id);
                        setConfirmId(null);
                      }}
                    >
                      确认删除
                    </button>
                  ) : (
                    <button
                      type="button"
                      aria-label="删除会话"
                      onClick={() => {
                        setConfirmId(item.id);
                        window.setTimeout(
                          () =>
                            setConfirmId((current) =>
                              current === item.id ? null : current,
                            ),
                          3000,
                        );
                      }}
                    >
                      删除
                    </button>
                  )}
                </div>
              </>
            )}
          </li>
        ))}
      </ul>
      {visibleTask.length > 0 && (
        <div className="session-task-group">
          <button
            type="button"
            className="session-task-toggle"
            aria-expanded={taskOpen}
            onClick={() => setTaskOpen((value) => !value)}
          >
            任务会话（{visibleTask.length}）
            <span aria-hidden="true">{taskOpen ? "▾" : "▸"}</span>
          </button>
          {taskOpen && (
            <ul>
              {visibleTask.map((item) => (
                <li key={item.id} className={item.id === activeId ? "active" : ""}>
                  {editingId === item.id ? (
                    <div className="session-rename">
                      <input
                        value={draftTitle}
                        autoFocus
                        onChange={(event) => setDraftTitle(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === "Enter" && !event.nativeEvent.isComposing)
                            submitRename(item.id);
                          if (event.key === "Escape") setEditingId(null);
                        }}
                        maxLength={100}
                      />
                      <button type="button" onClick={() => submitRename(item.id)}>
                        保存
                      </button>
                    </div>
                  ) : (
                    <>
                      <button
                        type="button"
                        className="session-item"
                        onClick={() => onOpen(item.id)}
                        title={item.preview || item.title}
                      >
                        <span className="session-title">{item.title}</span>
                        <span className="session-meta">
                          {item.message_count} 条 · {date(item.updated_at)}
                        </span>
                      </button>
                      <div className="session-actions">
                        <button
                          type="button"
                          aria-label="重命名会话"
                          onClick={() => {
                            setEditingId(item.id);
                            setDraftTitle(item.title);
                          }}
                        >
                          改名
                        </button>
                        {confirmId === item.id ? (
                          <button
                            type="button"
                            className="danger"
                            onClick={() => {
                              onDelete(item.id);
                              setConfirmId(null);
                            }}
                          >
                            确认删除
                          </button>
                        ) : (
                          <button
                            type="button"
                            aria-label="删除会话"
                            onClick={() => {
                              setConfirmId(item.id);
                              window.setTimeout(
                                () =>
                                  setConfirmId((current) =>
                                    current === item.id ? null : current,
                                  ),
                                3000,
                              );
                            }}
                          >
                            删除
                          </button>
                        )}
                      </div>
                    </>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {needle && visible.length === 0 && visibleTask.length === 0 && (
        <p className="chat-sessions-empty">没有匹配「{filter.trim()}」的会话。</p>
      )}
    </aside>
  );
}
