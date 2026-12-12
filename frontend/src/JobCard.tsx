import { date, isStale, relativeDays } from "./api";
import type { Job } from "./api";
import { Icon } from "./Icon";
import { needsFullJd } from "./jobs/shared";

// 来源中文名：档案页用动态注册表，卡片这里用静态子集即可（新来源进来先显示原名，不出错）。
export const sourceNames: Record<string, string> = {
  boss: "BOSS直聘",
  zhaopin: "智联招聘",
  "51job": "前程无忧",
  liepin: "猎聘",
  remotive: "Remotive",
  user_import: "用户导入",
  cninfo: "巨潮资讯",
};

// 管线状态名走共享元数据（2026-12-09 B4）：此前与 FavoritesView/TodayView 各持一份复制。
import { PIPELINE_NAMES, isDueOverdue } from "./jobs/pipelineMeta";

// 决策信息行（2026-12-06 批次 2 + 尾项）：适配分/可靠度来自最新报告（有才显示，「没出分」
// 不伪装）；完整 JD 无报告时给规则版「词项 命中/总数」预览；仅列表摘要显示「待补JD」；
// 管线状态来自岗位自身字段。分数是主观参考——title 里写明，不是录用概率。
function DecisionSignals({ item }: { item: Job }) {
  const dueOverdue = isDueOverdue(item.pipeline_due);
  const any =
    item.analysis_score != null ||
    item.reliability_score != null ||
    (item.rule_terms_total ?? 0) > 0 ||
    needsFullJd(item) ||
    item.description_status === "complete" ||
    item.pipeline_status ||
    item.quiet_days != null ||
    item.decide != null;
  if (!any) return null;
  return (
    <div className="job-card-signals">
      {item.analysis_score != null && (
        <span
          className="job-signal score"
          title="最新适配评估分；主观参考，不是录用概率"
        >
          适配 {Math.round(item.analysis_score)}
        </span>
      )}
      {item.analysis_score == null && (item.rule_terms_total ?? 0) > 0 && (
        <span
          className="job-signal"
          title={`规则版词项核对：JD 命中 ${item.rule_terms_total} 个技能词，简历可确认 ${item.rule_terms_hit} 个。仅词项核对不含语义判断，点「评估适配」出完整报告`}
        >
          词项 {item.rule_terms_hit}/{item.rule_terms_total}
        </span>
      )}
      {item.reliability_score != null && (
        <span className="job-signal" title="公司可靠度参考分（主观参考）">
          可靠 {Math.round(item.reliability_score)}
        </span>
      )}
      {item.description_status === "complete" && (
        <span className="job-signal muted" title="已取得完整岗位职责，可评估适配">
          完整JD
        </span>
      )}
      {needsFullJd(item) && item.analysis_score == null && (
        <span
          className="job-signal muted"
          title="仅列表摘要：先取得完整岗位职责（详情页「读取完整职责」）才能评估适配"
        >
          待补JD
        </span>
      )}
      {item.pipeline_status && (
        <span
          className={`job-signal${dueOverdue ? " overdue" : ""}`}
          title={`机会管线：${PIPELINE_NAMES[item.pipeline_status] || item.pipeline_status}${item.pipeline_due ? ` · 截止 ${item.pipeline_due}${dueOverdue ? "（逾期）" : ""}` : ""}`}
        >
          {PIPELINE_NAMES[item.pipeline_status] || item.pipeline_status}
          {dueOverdue ? " · 逾期" : ""}
        </span>
      )}
      {/* 大概无回音（2026-12-11 批次 6）：已投递后长期没变化、已不再每天提醒。只是标记，岗位与投递记录原样保留。 */}
      {item.quiet_days ? (
        <span
          className="job-signal muted"
          data-testid="job-quiet-signal"
          title={`已投递 ${item.quiet_days} 天没有变化，已不再每天提醒。有进展就推进状态；想继续等回音，在今日页或收藏夹回顾区点「继续跟进」。`}
        >
          无回音 {item.quiet_days} 天
        </span>
      ) : null}
      {/* 待决策结论（2026-12-12 批次 7B）：「不投」「稍后」是用户自己的判断，卡片照实显示。
          只是标记：档案与证据原样保留，详情页可「改回待决策」。 */}
      {item.decide === "no" && (
        <span
          className="job-signal muted"
          data-testid="job-decide-signal"
          title="你判了「不投」：不再出现在待决策队列，档案与证据原样保留。详情页可改回待决策"
        >
          不投
        </span>
      )}
      {item.decide === "later" && (
        <span
          className="job-signal muted"
          data-testid="job-decide-signal"
          title={`你判了「稍后」：${item.decide_until ? `${item.decide_until} 起` : "到期后"}回到待决策队列`}
        >
          稍后{item.decide_until ? ` · ${item.decide_until.slice(5)}` : ""}
        </span>
      )}
    </div>
  );
}

// 岗位卡：岗位档案与收藏夹两个列表共用同一份卡片。
// 卡片本体（勾选框 + 摘要 + 星标）在这里；两个视图各自附加的操作行经 actions/footer 插槽传入。
// compact（2026-11-22 收藏夹启用）：正文压成两行——标题+薪资一行，公司/地点/标签/来源/时间一行；档案列表保持纵排。
export function JobCard({
  item,
  selected,
  checked,
  busy,
  compact,
  onToggleSelection,
  onOpen,
  onToggleStar,
  actions,
  footer,
  keyboardFocus = false,
}: {
  item: Job;
  selected: boolean;
  checked: boolean;
  busy?: boolean;
  compact?: boolean;
  onToggleSelection: (id: string) => void;
  onOpen: (id: string) => void;
  onToggleStar: (item: Job) => void;
  actions?: React.ReactNode;
  footer?: React.ReactNode;
  // 键盘流（批次 2 D1 尾项）：↑↓ 在列表容器上移动时高亮的卡（仅视觉，不改选中）。
  keyboardFocus?: boolean;
}) {
  return (
    <div
      className={`job-card ${selected ? "selected" : ""}${checked ? " checked" : ""}${keyboardFocus ? " kb-focus" : ""}`}
    >
      <label className="job-card-check">
        <input
          type="checkbox"
          checked={checked}
          onChange={() => onToggleSelection(item.id)}
        />
        <span className="sr-only">
          选择岗位：{item.title} · {item.company}
        </span>
      </label>
      <button
        className={`job-card-body${compact ? " compact" : ""}`}
        aria-pressed={selected}
        onClick={() => onOpen(item.id)}
        title={`${item.title} · ${item.company}`}
      >
        {compact ? (
          <>
            <div className="job-card-title-row">
              <h3>{item.title}</h3>
              <span className="job-salary">{item.salary || "薪资未披露"}</span>
            </div>
            <div className="job-card-sub-row">
              <span className="job-company">{item.company}</span>
              <span className="job-location">
                <Icon name="pin" size={12} />
                {item.location || "地点待确认"}
              </span>
              {(item.tags || []).slice(0, 1).map((tag) => (
                <span className="job-tags" key={tag}>
                  <span>{tag}</span>
                </span>
              ))}
              {isStale(item.updated_at, 30) && (
                <span
                  className="stale-hint"
                  title="这份档案已超过 30 天未更新，薪资与职责可能已变化；可在收藏夹「反查」重读源站，或按原条件重新采集。"
                >
                  数据较旧
                </span>
              )}
              <span className="job-source">
                {sourceNames[item.source] || item.source}
              </span>
              <time title={date(item.updated_at)}>
                {relativeDays(item.updated_at, date(item.updated_at))}
              </time>
            </div>
            {/* 决策信号 compact 也渲染（2026-12-09 决策队列 B2）：收藏页是决策主场，
                适配分/可靠度/词项不该只有展开卡才看得到；无信号的卡不占行。 */}
            <DecisionSignals item={item} />
          </>
        ) : (
          <>
            <h3>{item.title}</h3>
            <span className="job-company">{item.company}</span>
            <div className="job-card-meta">
              <span className="job-salary">{item.salary || "薪资未披露"}</span>
              <span className="job-location">
                <Icon name="pin" size={12} />
                {item.location || "地点待确认"}
              </span>
              {(item.tags || []).slice(0, 1).map((tag) => (
                <span className="job-tags" key={tag}>
                  <span>{tag}</span>
                </span>
              ))}
            </div>
            <div className="job-card-bottom">
              <span className="job-source">
                {sourceNames[item.source] || item.source}
              </span>
              {isStale(item.updated_at, 30) && (
                <span
                  className="stale-hint"
                  title="这份档案已超过 30 天未更新，薪资与职责可能已变化；可在收藏夹「反查」重读源站，或按原条件重新采集。"
                >
                  数据较旧
                </span>
              )}
              <time title={date(item.updated_at)}>
                {relativeDays(item.updated_at, date(item.updated_at))}
              </time>
            </div>
            <DecisionSignals item={item} />
          </>
        )}
      </button>
      <button
        type="button"
        className={`job-card-star${item.starred ? " starred" : ""}`}
        aria-pressed={Boolean(item.starred)}
        disabled={Boolean(busy)}
        title={item.starred ? "取消收藏" : "收藏岗位，可稍后在收藏夹反查与横评"}
        onClick={(event) => {
          event.stopPropagation();
          onToggleStar(item);
        }}
      >
        <Icon name="star" size={15} />
      </button>
      {(actions || footer) && (
        <div className="job-card-extra">
          {actions}
          {footer}
        </div>
      )}
    </div>
  );
}
