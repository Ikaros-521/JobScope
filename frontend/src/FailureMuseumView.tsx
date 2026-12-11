import { useCallback, useEffect, useState } from "react";
import { Icon } from "./Icon";
import {
  date,
  errorMessage,
  getFailureMuseum,
  listInterviewWeakPoints,
} from "./api";
import type { FailureMuseum, InterviewDrillRef } from "./api";
import { useBackendReload } from "./backendStatus";
import { LoadError } from "./ui";

// 失败博物馆（2026-11-23）：跨场次失分模式报告（规则版）+ 已标注场次一览。
// 价值主张：孤立的失败是消耗，重复的失败被看见才是信号——报告只点名重复，
// 不给人打分；不可控因素列出来只为「这不是你的问题」。
// 2026-11-25：馆藏行加「错题强化」直达——把这场复盘里答得不好的题带去错题强化官重考。

const OUTCOME_NAMES: Record<string, string> = {
  self_positive: "自评满意",
  self_neutral: "自评一般",
  self_negative: "自评不满意",
  pass: "通过",
  fail: "未通过",
  unknown: "结果未知",
};
const SOURCE_NAMES: Record<string, string> = { mock: "模拟", real: "真实" };

export function FailureMuseumView({
  onOpenInterview,
  onOpenReport,
}: {
  onOpenInterview: (
    jobId?: string,
    focus?: string,
    drill?: InterviewDrillRef[],
  ) => void;
  // 「查看复盘」直达（2026-12-06）：模式 → 证据的回看链路，带 session_id 进面试间复盘页签。
  onOpenReport: (sessionId: string) => void;
}) {
  const [data, setData] = useState<FailureMuseum | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  // 首载 / 重试 / 后端恢复共用。此前读失败只出一条英文原样报错，页头永远停在「加载中…」
  // 且没有重试（批次 3 探测：失败博物馆卡在加载态）。
  const load = useCallback(async () => {
    setLoading(true);
    try {
      setData(await getFailureMuseum());
      setError("");
    } catch (err) {
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  useBackendReload(load);

  return (
    <div className="fm-page">
      <section className="page-intro compact">
        <h1 className="sr-only">失败博物馆</h1>
        <span className="revision-label">
          {data
            ? `已归档 ${data.report.total_sessions} 场 · 纯本地规则统计，不调用模型`
            : loading
              ? "加载中…"
              : "暂时读不到馆藏"}
        </span>
      </section>
      {/* 已有馆藏时重读不撤下旧内容（重试 / 后端恢复不闪一次加载态） */}
      {loading && !data ? (
        <div className="iv-state">
          加载博物馆…
          <span className="spinner" />
        </div>
      ) : !data ? (
        <LoadError message={error} onRetry={() => void load()} />
      ) : (
        <>
          {/* 已有馆藏、只是刷新失败：保留旧内容，顶部一条带重试的提示 */}
          {error && (
            <LoadError
              compact
              title="没能刷新"
              message={error}
              onRetry={() => void load()}
            />
          )}
          <PatternBoard
            data={data}
            onOpenInterview={onOpenInterview}
            onOpenReport={onOpenReport}
          />
        </>
      )}
    </div>
  );
}

function PatternBoard({
  data,
  onOpenInterview,
  onOpenReport,
}: {
  data: FailureMuseum;
  onOpenInterview: (
    jobId?: string,
    focus?: string,
    drill?: InterviewDrillRef[],
  ) => void;
  onOpenReport: (sessionId: string) => void;
}) {
  const report = data.report;
  const records = data.records;
  const [drilling, setDrilling] = useState("");

  // 错题强化直达：取这场归档对应复盘里的错题引用带去面试间；拉不到就空选进面板让用户自选。
  async function drillRecord(item: FailureMuseum["records"][number]) {
    if (drilling) return;
    setDrilling(item.id);
    let refs: InterviewDrillRef[] = [];
    try {
      const book = await listInterviewWeakPoints();
      refs = book.items
        .flatMap((entry) => entry.refs)
        .filter((ref) => ref.session_id === item.session_id);
    } catch {
      /* 错题本不可用不拦跳转 */
    }
    setDrilling("");
    onOpenInterview(item.job_id || "", "", refs);
  }

  // 归档行只存 tag id，显示名从分类学解析（失败时退回 id 本身）。
  const labels = new Map<string, string>(
    [...data.controlled, ...data.uncontrolled].map((item) => [
      item.id,
      item.label,
    ]),
  );
  if (!report.total_sessions)
    return (
      <div className="iv-state fm-empty">
        还没有馆藏。在「模拟面试」或「真实复盘」的报告页底部完成第一场归因标注，
        <br />
        系统会在这里点名跨场次重复出现的失分点。
      </div>
    );
  return (
    <>
      <section className="paper-panel fm-report">
        <h2>重复失分点</h2>
        {report.recurring.length ? (
          <div className="fm-recurring">
            {report.recurring.map((item) => (
              <div key={item.tag} className="fm-recurring-item">
                <span className="fm-tag-chip">{item.label}</span>
                <strong>{item.count} 次</strong>
                {item.negative || item.positive ? (
                  <span className="tiny-label">
                    失败 {item.negative} · 成功 {item.positive}
                  </span>
                ) : null}
                <p className="fm-advice">下一场：{item.advice}</p>
              </div>
            ))}
          </div>
        ) : (
          <p className="muted body-small">还没有跨场次重复出现的可控失分点。</p>
        )}
        {report.uncontrolled.length > 0 && (
          <>
            <h2>不可控环境因素</h2>
            <div className="fm-uncontrolled">
              {report.uncontrolled.map((item) => (
                <div
                  key={item.tag}
                  className="fm-uncontrolled-item"
                  title={item.hint}
                >
                  <span className="fm-tag-chip muted-chip">{item.label}</span>
                  <span className="tiny-label">×{item.count}</span>
                </div>
              ))}
            </div>
            <p className="tiny-label">这些不是你的问题：记下来，别内化。</p>
          </>
        )}
        {report.limitations.map((line) => (
          <p key={line} className="tiny-label fm-limit">
            {line}
          </p>
        ))}
      </section>
      <section className="paper-panel">
        <h2>馆藏一览</h2>
        {records.length === 0 ? (
          <p className="muted">没有已归档的场次。</p>
        ) : (
          <div className="fm-records">
            {records.map((item) => (
              <div key={item.id} className="fm-record">
                <span className={`fm-source ${item.source}`}>
                  {SOURCE_NAMES[item.source] ?? item.source}
                </span>
                <strong className="fm-record-title">
                  {[item.company, item.job_title].filter(Boolean).join(" · ") ||
                    "未命名场次"}
                </strong>
                {item.outcome && (
                  <span className="fm-outcome">
                    {OUTCOME_NAMES[item.outcome] ?? item.outcome}
                  </span>
                )}
                <span className="tiny-label">{date(item.updated_at)}</span>
                {item.session_id && (
                  <button
                    className="fm-record-report text-button"
                    title="回到这场面试的复盘报告"
                    onClick={() => onOpenReport(item.session_id)}
                  >
                    查看复盘
                  </button>
                )}
                <button
                  className="fm-record-drill text-button"
                  disabled={drilling === item.id}
                  title="把这场复盘里答得不好的题带去「错题强化官」，换问法重考一遍"
                  onClick={() => void drillRecord(item)}
                >
                  {drilling === item.id ? (
                    <span className="spinner" />
                  ) : (
                    <Icon name="mic" size={13} />
                  )}
                  错题强化
                </button>
                <div className="fm-record-tags">
                  {item.tags.map((tag) => (
                    <span
                      key={tag.tag}
                      className={`fm-tag-chip small${tag.scope === "uncontrolled" ? " muted-chip" : ""}`}
                      title={tag.note || undefined}
                    >
                      {labels.get(tag.tag) ?? tag.tag}
                      {tag.note ? `：${tag.note}` : ""}
                    </span>
                  ))}
                </div>
                {item.note && <p className="fm-record-note">{item.note}</p>}
              </div>
            ))}
          </div>
        )}
      </section>
    </>
  );
}
