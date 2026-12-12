import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";
import {
  api,
  date,
  errorMessage,
  getPipelineReview,
  getTask,
  patchJobs,
  post,
  startAppliedImport,
  startFavoritesImport,
  startDetailBatch,
  taskPollBudget,
} from "./api";
import { useBackendReload } from "./backendStatus";
import { LoadError } from "./ui";
import type {
  Job,
  OfferComparison,
  PageInfo,
  PipelineFunnel,
  PipelineFunnelBucket,
  PipelineFunnelCohort,
  PipelineFunnelStep,
  PipelineFunnelTrack,
  PipelineFunnelWeekday,
  PipelinePrescription,
  PipelineReview,
  Task,
} from "./api";
import { emptyPage, Pagination } from "./Pagination";
import { toast } from "./toast";
import { addCompareCompany } from "./compareSelectionStore";
import { JobCard } from "./JobCard";
import { Icon } from "./Icon";
import { PipelineFollowEditor } from "./PipelineFollowEditor";
import { OutreachEditor } from "./OutreachEditor";
import { analyzeBatch, quickAnalyzeJob } from "./jobs/quickAnalyze";
import { trackedFeedback } from "./researchWatch";
import { needsFullJd } from "./jobs/shared";
import { QuietFollowUps, continueFollowing } from "./jobs/QuietFollowUps";
import { CardMoreMenu } from "./jobs/CardMoreMenu";

// 任务状态中文名（局部子集即可；档案页的完整表随来源注册表动态组装，这里不必复用）。
const taskStatusNames: Record<string, string> = {
  running: "反查中",
  pending: "等待中",
  completed: "已完成",
  failed: "失败",
  needs_login: "需要登录",
  needs_verification: "需要验证",
  backoff: "退避等待",
  identity_pending: "待确认主体",
  cancelled: "已取消",
  interrupted: "已中止",
};

// 机会管线元数据已抽到 jobs/pipelineMeta（2026-12-09 B4）：JobResearch 值导入这里
// 曾把整个视图拖进首包，现在各视图直接从常量模块取，不再经过本视图转发。
import { PIPELINE_ORDER, PIPELINE_NAMES, isDueOverdue } from "./jobs/pipelineMeta";
type PipelineFilter = "" | "tracked" | (typeof PIPELINE_ORDER)[number];
const PIPELINE_FILTERS: { id: PipelineFilter; label: string }[] = [
  { id: "", label: "全部收藏" },
  { id: "tracked", label: "管线中" },
  ...PIPELINE_ORDER.map((status) => ({
    id: status as PipelineFilter,
    label: PIPELINE_NAMES[status],
  })),
];

// 漏斗转化与归因（2026-11-22）：曾到达口径的转化率一行 + 归因/批次/周几几组切片。
// 样本量如实随行：n≥1 就计算展示，n<10 在悬浮提示里标注「参考有限」——数字无门槛，价值随样本说明。
const WEEKDAY_NAMES = [
  "",
  "周一",
  "周二",
  "周三",
  "周四",
  "周五",
  "周六",
  "周日",
];
const smallSampleNote = (n: number) =>
  n < 10 ? `（仅 ${n} 条，参考有限）` : "";

function cycleTitle(step: PipelineFunnelStep) {
  if (step.cycle_n === 0) return "尚无可算周期的样本";
  const base = `样本 ${step.cycle_n} 条 · 平均 ${step.cycle_days} 天 · 半数在 ${step.p25_days}–${step.p75_days} 天内推进`;
  return base + smallSampleNote(step.cycle_n);
}

// 求职线分组（2026-11-22 P1）：主线（现有经验保底）与转型线（新叙事）分开看三步转化。
// 两类岗位混在总口径里会让「最低转化环节」失真——保底线天然高、转型线天然低，混算互相掺水。
function TrackPanel({ tracks }: { tracks: PipelineFunnelTrack[] }) {
  return (
    <div className="attribution-group">
      <table>
        <thead>
          <tr>
            <th title="在跟进弹窗给岗位设「求职线」后，这里按线分开算三步转化；未设线的岗位只进总口径。样本量随行如实标注。">
              按求职线
            </th>
            <th>意向→已投</th>
            <th>已投→约面</th>
            <th>约面→Offer</th>
          </tr>
        </thead>
        <tbody>
          {tracks.map((item) => (
            <tr key={item.track}>
              <td>{item.label}</td>
              {item.steps.map((step) => (
                <td key={step.to}>
                  <b title={cycleTitle(step)}>
                    {step.rate === null
                      ? "—"
                      : `${Math.round(step.rate * 100)}%`}
                  </b>
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function FunnelPanel({ funnel }: { funnel: PipelineFunnel }) {
  if (!funnel.steps.some((step) => step.rate !== null)) return null;
  const groups: {
    title: string;
    hint: string;
    buckets: PipelineFunnelBucket[];
  }[] = [
    {
      title: "按来源",
      hint: "各渠道岗位的约面率对比",
      buckets: funnel.attribution.by_source,
    },
    {
      title: "按简历",
      hint: "定制简历与通用简历的约面率对比",
      buckets: funnel.attribution.by_resume,
    },
    {
      title: "按可靠度分带",
      hint: "约面率与分数高低序明显相悖时，评分规则该调了",
      buckets: funnel.attribution.by_reliability,
    },
  ];
  return (
    <>
      <div className="pipeline-funnel">
        {funnel.steps.map((step) => (
          <span
            key={step.to}
            className="funnel-step"
            title={`累计到达口径（事件流∪当前状态）。${cycleTitle(step)}`}
          >
            {PIPELINE_NAMES[step.from]}→{PIPELINE_NAMES[step.to]}{" "}
            <b>
              {step.rate === null
                ? "数据不足"
                : `${Math.round(step.rate * 100)}%`}
            </b>
            {step.median_days !== null && (
              <span className="tiny-label"> · 中位 {step.median_days} 天</span>
            )}
          </span>
        ))}
        {funnel.archived_untracked > 0 && (
          <span
            className="tiny-label"
            title="事件流上线前的归档岗位没有历史，不计入转化分母"
          >
            {funnel.archived_untracked} 条归档无历史
          </span>
        )}
      </div>
      {funnel.tracks && funnel.tracks.length > 0 && (
        <TrackPanel tracks={funnel.tracks} />
      )}
      <div className="pipeline-attribution">
        {groups
          .filter((group) => group.buckets.some((item) => item.applied > 0))
          .map((group) => (
            <div key={group.title} className="attribution-group">
              {/* 组标题并入表头首格——不再单独占一行（2026-11-22 用户反馈：左上角第一个头不该自己换行）。 */}
              <table>
                <thead>
                  <tr>
                    <th title={group.hint}>{group.title}</th>
                    <th>已投</th>
                    <th>约面</th>
                    <th>约面率</th>
                  </tr>
                </thead>
                <tbody>
                  {group.buckets
                    .filter((item) => item.applied > 0)
                    .map((item) => (
                      <tr key={item.key}>
                        <td>{item.label}</td>
                        <td>{item.applied}</td>
                        <td>{item.interviewing}</td>
                        <td>
                          <b>
                            {item.interview_rate === null
                              ? "—"
                              : `${Math.round(item.interview_rate * 100)}%`}
                          </b>
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
          ))}
        {funnel.cohorts && funnel.cohorts.length > 0 && (
          <CohortPanel cohorts={funnel.cohorts} />
        )}
        {funnel.by_weekday &&
          funnel.by_weekday.some((day) => day.applied > 0) && (
            <WeekdayPanel
              weekdays={funnel.by_weekday.filter((day) => day.applied > 0)}
            />
          )}
      </div>
    </>
  );
}

// 投递批次（P2）：同一周首次投递的岗位为一批，看这批累计走到约面/Offer 的比例与仍在推进的存量。
// 「仍在推进」是当前状态还活跃（已投/面试中）的岗位数；已移出管线的不在其中。
function CohortPanel({ cohorts }: { cohorts: PipelineFunnelCohort[] }) {
  return (
    <div className="attribution-group">
      <table>
        <thead>
          <tr>
            <th title="按首次投递周分批，追踪这批岗位累计走到约面/Offer 的比例。样本量小的批次参考有限；批次随事件流积累逐周变准。">
              按投递批次
            </th>
            <th>投递</th>
            <th>约面</th>
            <th>Offer</th>
            <th>仍在推进</th>
          </tr>
        </thead>
        <tbody>
          {cohorts.map((item) => (
            <tr key={item.week_start}>
              <td>{item.week_start.slice(5)}</td>
              <td>{item.applied}</td>
              <td>{item.interviewing}</td>
              <td>{item.offer}</td>
              <td>
                <b>{item.active}</b>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// 周几投递（P2）：按首次投递的星期几看约面率。差异小或样本少都不下结论，数字自己说话。
function WeekdayPanel({ weekdays }: { weekdays: PipelineFunnelWeekday[] }) {
  return (
    <div className="attribution-group">
      <table>
        <thead>
          <tr>
            <th title="按首次投递的星期几统计约面率；样本少时参考有限，不构成「哪天投更好」的结论。">
              周几投递
            </th>
            <th>投递</th>
            <th>约面率</th>
          </tr>
        </thead>
        <tbody>
          {weekdays.map((day) => (
            <tr key={day.weekday}>
              <td>{WEEKDAY_NAMES[day.weekday]}</td>
              <td>{day.applied}</td>
              <td>
                <b title={smallSampleNote(day.applied) || undefined}>
                  {day.rate === null
                    ? "—"
                    : `${Math.round(day.rate * 100)}%${smallSampleNote(day.applied) ? " *" : ""}`}
                </b>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {/* 统计口径随数字静态可见（2026-12-06）：不依赖 hover，打印/截屏也不丢。 */}
      {weekdays.some((day) => day.rate !== null && day.applied < 10) && (
        <p className="tiny-label weekday-legend">＊ 样本不足 10，仅供参考。</p>
      )}
    </div>
  );
}

// Offer 对比（2026-11-22 P1）：Offer 状态岗位并排——薪资、可靠度分带、与本地薪资基线的差值。
// 基线差值只对「城市+角色可比」的岗位有值，是参考不是该不该去的结论。
// 跑道链接（P2）：金额原值永远不出「生存跑道」页，这里只放一行跳转提示。
function OffersPanel({
  offers,
  onOpenJob,
  onOpenRunway,
}: {
  offers: OfferComparison[];
  onOpenJob: (id: string) => void;
  onOpenRunway?: () => void;
}) {
  const salaryText = (item: OfferComparison) =>
    item.salary_monthly_min && item.salary_monthly_max
      ? `${Math.round(item.salary_monthly_min / 1000)}–${Math.round(item.salary_monthly_max / 1000)}K`
      : item.salary || "—";
  return (
    <div className="pipeline-offers">
      <h4 title="Offer 状态的岗位并排；基线差值只对城市+角色可比的岗位计算，是参考不是结论">
        Offer 对比
      </h4>
      <table>
        <thead>
          <tr>
            <th>岗位</th>
            <th>月薪</th>
            <th>可靠度</th>
            <th>vs 薪资基线</th>
          </tr>
        </thead>
        <tbody>
          {offers.map((item) => {
            const delta =
              item.baseline_delta === null || item.baseline_delta === undefined
                ? null
                : `${item.baseline_delta >= 0 ? "+" : ""}${Math.round(item.baseline_delta * 100)}%`;
            return (
              <tr key={item.id}>
                <td>
                  <button
                    type="button"
                    className="text-button"
                    onClick={() => onOpenJob(item.id)}
                  >
                    {item.title} · {item.company}
                  </button>
                </td>
                <td>{salaryText(item)}</td>
                <td>{item.reliability_band || "未评估"}</td>
                <td>
                  <b
                    title={
                      item.baseline_note
                        ? `${item.baseline_note}（中位 ${item.baseline_median}）`
                        : undefined
                    }
                  >
                    {delta || "—"}
                  </b>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
      {onOpenRunway && (
        <p className="tiny-label runway-link">
          纠结能不能接时，先看生存跑道：
          <button type="button" className="text-button" onClick={onOpenRunway}>
            去生存跑道
            <Icon name="arrow" size={12} />
          </button>
        </p>
      )}
    </div>
  );
}

// 行动处方（2026-11-22）：漏斗数据 → 可执行动作。规则版确定性结论，每卡 = 现象+依据+动作+跳转；
// 指路不施压——数字只是排序与事实，语气同收藏页回顾（不评分不排名）。
function PrescriptionPanel({
  items,
  onNavigate,
}: {
  items: PipelinePrescription[];
  onNavigate: (target: PipelinePrescription["target"]) => void;
}) {
  if (items.length === 0) return null;
  return (
    <div className="pipeline-prescriptions">
      <h4 title="按本地漏斗数据自动生成的行动建议；样本不足时只提示积累数据，不硬编结论">
        行动处方
      </h4>
      <ul className="prescription-list">
        {items.map((item) => (
          <li key={item.id} className={`prescription-item ${item.level}`}>
            <div className="prescription-head">
              <b>{item.title}</b>
              <button
                type="button"
                className="text-button"
                onClick={() => onNavigate(item.target)}
              >
                {item.cta}
                <Icon name="arrow" size={12} />
              </button>
            </div>
            <span className="tiny-label">{item.evidence}</span>
            <p className="prescription-action">{item.action}</p>
          </li>
        ))}
      </ul>
    </div>
  );
}

// 收藏夹：标星岗位的集中视图。只做轻列表（筛选/勾选/批量反查/横评/取消收藏），
// 点卡片跳回岗位研究看完整详情——详情工作台（求职参考、评估适配）不在这里重复。
// 反查走既有详情采集管道：单条同步接口，多条走批量任务+轮询；未登录/需验证原样透出。
export function FavoritesView({
  onOpenJob,
  onOpenCompare,
  onOpenBossImport,
  onChange,
  onPrescriptionNavigate,
  onOpenRunway,
  filterRequest,
}: {
  onOpenJob: (jobId: string) => void;
  onOpenCompare: () => void;
  // Boss 同步完成后的「去捕获篮」动作：跳岗位页开「从 Boss 导入」弹窗（App 层信号）。
  onOpenBossImport: () => void;
  onChange: () => void;
  onPrescriptionNavigate?: (target: PipelinePrescription["target"]) => void;
  onOpenRunway?: () => void;
  // 处方卡「筛选管线中」（2026-12-06）：App 层的跳转信号——token 变化即切到管线中页签。
  filterRequest?: { pipeline: string; token: number } | null;
}) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [info, setInfo] = useState<PageInfo>(emptyPage);
  const [loading, setLoading] = useState(true);
  // 列表读取失败的原因（批次 3）：此前读失败直接落到空列表，显示成「还没有收藏的岗位」
  const [loadError, setLoadError] = useState("");
  // 页签记忆（批次 3 D10）：记住上次的管线筛选（关键词/来源不记，避免意外残留）。
  const [draft, setDraft] = useState(() => {
    let pipeline = "";
    try {
      pipeline = localStorage.getItem("jobscope-favorites-tab") || "";
    } catch {
      /* 存储不可用时从默认开始 */
    }
    return { q: "", source: "", pipeline };
  });
  useEffect(() => {
    try {
      localStorage.setItem("jobscope-favorites-tab", draft.pipeline);
    } catch {
      /* 同上 */
    }
  }, [draft.pipeline]);
  const filters = useRef({ q: "", source: "", pipeline: "" });
  const requestToken = useRef(0);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  // 保存已见岗位的公司快照：分页不会丢失选中岗位所属公司。
  const selectedCompanies = useRef(new Map<string, string>());
  const [selectionNotice, setSelectionNotice] = useState("");
  const [busy, setBusy] = useState("");
  const [recheckTask, setRecheckTask] = useState<Task | null>(null);
  const recheckTimer = useRef(0);
  // Boss 投递记录同步（2026-11-23）：后台任务，进行中只禁用入口，不锁整条工具条。
  const [appliedSyncing, setAppliedSyncing] = useState(false);
  const appliedTimer = useRef(0);
  // Boss 收藏同步（2026-12-09）：同一形态的第二个通道，读「感兴趣」列表。
  const [favoritesSyncing, setFavoritesSyncing] = useState(false);
  const favoritesTimer = useRef(0);
  const [review, setReview] = useState<PipelineReview | null>(null);
  // 回顾读失败的提示文案（数据四态：读失败落「错误态 + 重试」，不静默成「没有回顾」）。
  const [reviewError, setReviewError] = useState("");
  // 跟进编辑弹窗的目标岗位（2026-11-18）：下一步行动 + 截止日。
  const [followJob, setFollowJob] = useState<Job | null>(null);
  // 触达话术弹窗的目标岗位（2026-11-22）：打招呼/跟进消息生成与版本 A/B。
  const [outreachJob, setOutreachJob] = useState<Job | null>(null);

  // 处方卡跳转信号（2026-12-06）：在收藏页上点「筛选管线中」不再是空操作——
  // 直接把列表筛到对应管线状态并滚到列表（批次 2 D3 直达）；从今日页跳来也同样落位。
  const listAnchorRef = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    if (!filterRequest) return;
    const pipeline = filterRequest.pipeline as "" | (typeof PIPELINE_ORDER)[number];
    setDraft((current) => ({ ...current, pipeline }));
    void load({ q: "", source: "", pipeline }, 1);
    listAnchorRef.current?.scrollIntoView({ behavior: "smooth", block: "start" });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filterRequest?.token]);

  const load = useCallback(async (next = filters.current, page = 1) => {
    if (
      next.q !== filters.current.q ||
      next.source !== filters.current.source ||
      next.pipeline !== filters.current.pipeline
    ) {
      setSelectedIds(new Set());
      selectedCompanies.current.clear();
      setSelectionNotice("筛选已变更，已清空此前跨页选择。");
    }
    filters.current = next;
    const params = new URLSearchParams({
      starred: "true",
      q: next.q,
      source: next.source,
      pipeline_status: next.pipeline,
      page_size: "100",
    });
    params.set("page", String(page));
    const token = ++requestToken.current;
    try {
      const data = await api<PageInfo & { jobs: Job[] }>(
        `/jobs?${params.toString()}`,
      );
      if (token === requestToken.current) {
        data.jobs.forEach((item) =>
          selectedCompanies.current.set(item.id, item.company),
        );
        setJobs(data.jobs);
        setInfo(data);
        setLoadError("");
      }
      return data.jobs;
    } catch (err) {
      // 读失败记下原因并照常抛出（调用方的 toast 不变）；列表空时显示错误态而不是「还没有收藏」
      if (token === requestToken.current) setLoadError(errorMessage(err));
      throw err;
    }
  }, []);

  // 首载 / 重试 / 后端恢复共用的入口：失败已落 loadError，这里只负责收尾
  const fetchList = useCallback(async () => {
    setLoading(true);
    try {
      await load();
    } catch {
      /* 已落 loadError */
    } finally {
      setLoading(false);
    }
  }, [load]);
  useBackendReload(fetchList);

  const loadReview = useCallback(async () => {
    try {
      setReview(await getPipelineReview());
      setReviewError("");
    } catch (err) {
      // 读失败不谎报成「没有回顾」：已加载的旧内容照常保留，面板顶部一条带重试的提示。
      setReviewError(errorMessage(err));
    }
  }, []);

  useEffect(() => {
    void fetchList();
    void loadReview();
    return () => {
      window.clearInterval(recheckTimer.current);
      window.clearTimeout(appliedTimer.current);
      window.clearTimeout(favoritesTimer.current);
    };
  }, [fetchList, loadReview]);

  // Boss 同步完成提示（2026-12-09）：后台消息里说「已入捕获篮」/「请到捕获篮确认」的，
  // 附带「去捕获篮」动作——条目要确认入库才会出现在库里，别让它压在篮子里没人看见。
  function syncDoneToast(message: string, completed: boolean) {
    const kind = completed ? "notice" : "error";
    if (completed && /捕获篮/.test(message)) {
      toast(message, kind, false, { label: "去捕获篮", onClick: onOpenBossImport });
    } else {
      toast(message || "同步结束", kind);
    }
  }

  function run(key: string, action: () => Promise<void>) {
    setBusy(key);
    void action()
      .catch((err) => toast((err as Error).message, "error"))
      .finally(() => setBusy(""));
  }

  // 管线筛选的唯一入口（2026-12-06）：页签 chip 与页首汇总条共用，避免两处逻辑漂移。
  // 与原 chip 行为一致：连带应用未点「筛选」的草稿关键词与来源。
  function applyPipelineFilter(pipeline: string) {
    run("pipeline", async () => {
      setDraft({ ...draft, pipeline });
      await load(
        { ...filters.current, q: draft.q, source: draft.source, pipeline },
        1,
      );
    });
  }

  function watchRecheck(taskId: string) {
    window.clearInterval(recheckTimer.current);
    // 轮询上限走 taskPollBudget（全站任务轮询统一口径，见 api.ts）。
    const budget = taskPollBudget(900);
    recheckTimer.current = window.setInterval(() => {
      void getTask(taskId)
        .then((data) => {
          setRecheckTask(data.task);
          if (!["running", "pending"].includes(data.task.status)) {
            window.clearInterval(recheckTimer.current);
            toast(
              `${taskStatusNames[data.task.status] || data.task.status}：${data.task.message || "反查结束"}`,
              data.task.status === "completed" ? "notice" : "error",
            );
            void load();
            onChange();
          } else if (!budget.tick(data.task)) {
            window.clearInterval(recheckTimer.current);
            toast(
              "反查等待超时，请到「数据与采集 → 任务记录」查看进展",
              "error",
            );
          }
        })
        .catch(() => window.clearInterval(recheckTimer.current));
    }, 2000);
  }

  // Boss 投递记录同步：读「已投递」列表，库里已有的岗位回填管线状态（Boss 记录的投递时间），
  // 不在库的进捕获篮。轮询到终态后刷新列表与回顾；设轮询上限，后端重启时不无限等。
  // 排队等浏览器的轮次不计入（taskPollBudget）：浏览器被批量研究占着时同步先排队是正常现象。
  async function syncApplied() {
    setAppliedSyncing(true);
    const poll = (
      taskId: string,
      budget: ReturnType<typeof taskPollBudget>,
      latest: Task | null,
    ) => {
      appliedTimer.current = window.setTimeout(
        async () => {
          try {
            const task = (await getTask(taskId)).task;
            if (
              ["running", "pending"].includes(task.status) &&
              budget.tick(task)
            ) {
              poll(taskId, budget, task);
              return;
            }
            setAppliedSyncing(false);
            syncDoneToast(
              task.message || "投递记录同步结束",
              task.status === "completed",
            );
            if (task.status === "completed") {
              void load();
              void loadReview();
              onChange();
            }
          } catch {
            setAppliedSyncing(false);
          }
        },
        budget.delay(latest, 2500),
      );
    };
    try {
      const task = (await startAppliedImport()).task;
      poll(task.id, taskPollBudget(600), null);
    } catch (error) {
      setAppliedSyncing(false);
      toast((error as Error).message, "error");
    }
  }

  // Boss 收藏同步（2026-12-09）：读 Boss「感兴趣」（收藏）列表——自动翻页并顺带读取详情，
  // 新岗位进捕获篮（详情完整的重复岗位按去重闸跳过）。确认入库后才出现在岗位与收藏列表，
  // 所以完成提示带「去捕获篮」动作；轮询形态与投递同步一致。
  async function syncFavorites() {
    setFavoritesSyncing(true);
    const poll = (
      taskId: string,
      budget: ReturnType<typeof taskPollBudget>,
      latest: Task | null,
    ) => {
      favoritesTimer.current = window.setTimeout(
        async () => {
          try {
            const task = (await getTask(taskId)).task;
            if (
              ["running", "pending"].includes(task.status) &&
              budget.tick(task)
            ) {
              poll(taskId, budget, task);
              return;
            }
            setFavoritesSyncing(false);
            syncDoneToast(
              task.message || "收藏同步结束",
              task.status === "completed",
            );
            if (task.status === "completed") {
              void onChange();
            }
          } catch {
            setFavoritesSyncing(false);
          }
        },
        budget.delay(latest, 2500),
      );
    };
    try {
      const task = (await startFavoritesImport()).task;
      poll(task.id, taskPollBudget(600), null);
    } catch (error) {
      setFavoritesSyncing(false);
      toast((error as Error).message, "error");
    }
  }

  function toggleSelection(id: string) {
    setSelectionNotice("");
    setSelectedIds((previous) => {
      const next = new Set(previous);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }
  const allPageSelected =
    jobs.length > 0 && jobs.every((item) => selectedIds.has(item.id));
  function togglePageSelection() {
    setSelectionNotice("");
    setSelectedIds((previous) => {
      const next = new Set(previous);
      if (jobs.length > 0 && jobs.every((item) => next.has(item.id)))
        jobs.forEach((item) => next.delete(item.id));
      else jobs.forEach((item) => next.add(item.id));
      return next;
    });
  }

  function joinCompare(item: Job) {
    const result = addCompareCompany(item.company);
    if (result === "exists") {
      toast("这家公司已在横评列表里。");
      return;
    }
    if (result === "full") {
      toast("横评最多 8 家，先在数据分析页移除几家再加入。", "error");
      return;
    }
    toast("已加入横评，可继续评估其他公司", "notice", false, {
      label: "去横评",
      onClick: onOpenCompare,
    });
  }

  function compareSelectedCompanies() {
    // 横评比的是公司：选中岗位的公司去重后逐个加入，满了如实告知几条没进。
    const companies = [
      ...new Set(
        [...selectedIds]
          .map((id) => (selectedCompanies.current.get(id) || "").trim())
          .filter(Boolean),
      ),
    ];
    if (!companies.length) {
      toast("先勾选要横评的岗位");
      return;
    }
    let added = 0,
      exists = 0,
      full = 0;
    for (const company of companies) {
      const result = addCompareCompany(company);
      if (result === "added") added += 1;
      else if (result === "exists") exists += 1;
      else full += 1;
    }
    const parts = [`已加入 ${added} 家`];
    if (exists) parts.push(`${exists} 家已在列表`);
    if (full) parts.push(`${full} 家超出 8 家上限未加入`);
    toast(parts.join("，"), "notice", false, {
      label: "去横评",
      onClick: onOpenCompare,
    });
  }

  const recheckSelected = () =>
    run("recheck", async () => {
      const result = await startDetailBatch([...selectedIds]);
      setRecheckTask(result.task);
      watchRecheck(result.task.id);
    });
  const unstarSelected = () =>
    run("unstar", async () => {
      const result = await patchJobs([...selectedIds], { starred: false });
      toast(`已取消收藏 ${result.updated} 份岗位`);
      setSelectedIds(new Set());
      await load();
      onChange();
    });
  // 键盘流（2026-12-09 B4 补齐，与岗位档案列表同款）：列表容器获焦后 ↑↓ 高亮、
  // Enter 打开岗位、S 切换收藏（收藏夹里 S=移出管线）。只在事件目标为容器自身时生效。
  const favListRef = useRef<HTMLDivElement | null>(null);
  const [keyboardIndex, setKeyboardIndex] = useState(-1);
  useEffect(() => {
    setKeyboardIndex(-1);
  }, [jobs]);
  useEffect(() => {
    if (keyboardIndex < 0) return;
    favListRef.current?.children[keyboardIndex]?.scrollIntoView({
      block: "nearest",
    });
  }, [keyboardIndex]);
  function handleListKeyDown(event: ReactKeyboardEvent<HTMLDivElement>) {
    if (event.target !== event.currentTarget || jobs.length === 0) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      setKeyboardIndex((current) => {
        if (event.key === "ArrowDown")
          return Math.min(current + 1, jobs.length - 1);
        return current <= 0 ? 0 : current - 1;
      });
      return;
    }
    if (keyboardIndex < 0 || keyboardIndex >= jobs.length) return;
    const item = jobs[keyboardIndex];
    if (event.key === "Enter") {
      event.preventDefault();
      onOpenJob(item.id);
    } else if (
      (event.key === "s" || event.key === "S") &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey
    ) {
      event.preventDefault();
      toggleStar(item);
    }
  }
  const toggleStar = (item: Job) =>
    run(`star-${item.id}`, async () => {
      const result = await patchJobs([item.id], { starred: !item.starred });
      if (item.starred)
        setSelectedIds((previous) => {
          const next = new Set(previous);
          next.delete(item.id);
          return next;
        });
      await load();
      onChange();
      if (!item.starred) {
        // 标星即评估（批次 2 D2）+ 标星即补齐求职参考（批次 4 D）：开关打开时后端已自动起跑，
        // 这里只如实提示；开关关闭且未出分时给一键评估动作（点击命中同一注册表，不会重复跑）。
        const auto = result.auto_analysis_started || 0;
        toast(
          trackedFeedback(result, "已收藏，可在收藏夹反查与横评"),
          "notice",
          false,
          auto === 0 && !needsFullJd(item)
            ? {
                label: "评估适配",
                onClick: () => quickAnalyzeJob(item.id, () => void load()),
              }
            : undefined,
        );
      }
    });
  const recheckOne = (item: Job) =>
    run(`recheck-${item.id}`, async () => {
      const result = await post<{ task: Task; job: Job }>(
        `/jobs/${encodeURIComponent(item.id)}/detail`,
      );
      toast(
        result.task.message,
        result.task.status === "completed" ? "notice" : "error",
      );
      await load();
      onChange();
    });

  const rechecking = Boolean(
    recheckTask && ["running", "pending"].includes(recheckTask.status),
  );
  return (
    <section className="favorites-view" aria-label="收藏夹">
      <section className="paper-panel favorites-panel">
        {reviewError ? (
          <LoadError compact message={reviewError} onRetry={() => void loadReview()} />
        ) : null}
        {/* 机会管线回顾：纯本地统计，指路不施压——待跟进只是「看一眼进展」的提醒，不评分不排名。 */}
        {review && Object.keys(review.totals).length ? (
          <div className="pipeline-review">
            <div className="pipeline-review-totals">
              {PIPELINE_ORDER.map((status) => (
                <button
                  key={status}
                  type="button"
                  className="pipeline-chip-stat"
                  title={`筛选到「${PIPELINE_NAMES[status]}」页签`}
                  onClick={() => applyPipelineFilter(status)}
                >
                  <b>{review.totals[status] || 0}</b>
                  {PIPELINE_NAMES[status]}
                </button>
              ))}
            </div>
            {review.prescriptions && onPrescriptionNavigate && (
              <PrescriptionPanel
                items={review.prescriptions.prescriptions}
                onNavigate={onPrescriptionNavigate}
              />
            )}
            {review.follow_ups.length > 0 ? (
              <div className="pipeline-followups">
                <strong>超 {review.stale_days} 天未跟进</strong>
                <ul>
                  {review.follow_ups.map((item) => (
                    <li key={item.id}>
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => onOpenJob(item.id)}
                      >
                        {item.title} · {item.company}
                      </button>
                      <span className="tiny-label">
                        「{PIPELINE_NAMES[item.status]}」自{" "}
                        {date(item.changed_at)}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
            {/* 大概无回音（2026-12-11 批次 6）：超期的已投递岗位收成一行，不再每天催。 */}
            <QuietFollowUps
              quiet={review.quiet}
              onOpenJob={onOpenJob}
              onChanged={() => {
                void loadReview();
                void load();
                onChange();
              }}
            />
          </div>
        ) : null}
        {/* 处方卡直达的滚动锚点（2026-12-06 批次 2 D3）：落到工具条而不是页首回顾卡。 */}
        <div ref={listAnchorRef} aria-hidden="true" />
        <div className="favorites-toolbar">
          <div className="pipeline-filter" role="group" aria-label="管线筛选">
            {PIPELINE_FILTERS.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`pipeline-filter-chip${draft.pipeline === item.id ? " active" : ""}`}
                onClick={() => applyPipelineFilter(item.id)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <form
            className="favorites-filters"
            onSubmit={(event) => {
              event.preventDefault();
              run("filter", async () => {
                await load({ ...draft }, 1);
              });
            }}
          >
            <label className="search-input">
              <Icon name="search" size={16} />
              <span className="sr-only">收藏内搜索</span>
              <input
                value={draft.q}
                onChange={(event) =>
                  setDraft({ ...draft, q: event.target.value })
                }
                placeholder="在收藏的岗位中搜索"
                maxLength={300}
              />
            </label>
            <button
              className="button secondary small"
              type="submit"
              disabled={busy === "filter"}
            >
              筛选
            </button>
          </form>
          <div className="favorites-batch">
            <button
              type="button"
              className="button secondary small"
              disabled={favoritesSyncing || appliedSyncing || Boolean(busy)}
              title="一键读取 Boss 收藏（感兴趣）列表：自动翻页并顺带读取详情，新岗位进入捕获篮；完成后需在岗位页「从 Boss 导入」的捕获篮确认入库（默认加星）。库里已有完整详情的岗位会自动跳过"
              onClick={() => void syncFavorites()}
            >
              {favoritesSyncing ? "收藏同步中…" : "同步 Boss 收藏"}
            </button>
            <button
              type="button"
              className="button secondary small"
              disabled={appliedSyncing || favoritesSyncing || Boolean(busy)}
              title="读取 Boss「已投递」列表：库里已有的岗位标记为已投递（按 Boss 记录的投递时间），不在库的进入捕获篮；已是面试中 / Offer / 归档的只补记投递时间，不改状态"
              onClick={() => void syncApplied()}
            >
              {appliedSyncing ? "投递同步中…" : "同步 Boss 投递"}
            </button>
            {(() => {
              // 批量评估（批次 2 D2）：本页缺适配分且 JD 完整的岗位一键起后台 run。
              const pending = jobs.filter(
                (item) =>
                  item.analysis_score == null &&
                  item.description_status === "complete",
              );
              if (pending.length === 0) return null;
              return (
                <button
                  type="button"
                  className="button secondary small"
                  disabled={Boolean(busy)}
                  title="对本页未评估且已有完整 JD 的岗位批量发起后台评估（需已绑定分析模型；每日上限 20 份）"
                  onClick={() =>
                    run("analyze-batch", async () => {
                      await analyzeBatch(pending.map((item) => item.id));
                    })
                  }
                >
                  评估未评（{pending.length}）
                </button>
              );
            })()}
            <label className="agent-checkbox">
              <input
                type="checkbox"
                checked={allPageSelected}
                disabled={Boolean(busy)}
                onChange={togglePageSelection}
              />
              本页全选
            </label>
            {selectedIds.size > 0 && (
              <>
                <span className="tiny-label">
                  跨页已选 {selectedIds.size} 项（本页{" "}
                  {jobs.filter((item) => selectedIds.has(item.id)).length} 项）
                </span>
                <button
                  className="button secondary small"
                  disabled={Boolean(busy) || rechecking}
                  title="用项目浏览器重读源站原帖，刷新薪资与完整JD；未登录时会提示先登录"
                  onClick={recheckSelected}
                >
                  反查选中
                </button>
                <button
                  className="button secondary small"
                  disabled={Boolean(busy)}
                  onClick={compareSelectedCompanies}
                >
                  横评选中公司
                </button>
                <button
                  className="button secondary small danger-text"
                  disabled={Boolean(busy)}
                  onClick={unstarSelected}
                >
                  取消收藏
                </button>
                <button
                  className="text-button"
                  onClick={() => setSelectedIds(new Set())}
                >
                  取消
                </button>
              </>
            )}
          </div>
        </div>
        {selectionNotice && (
          <p role="status" className="tiny-label">
            {selectionNotice}
          </p>
        )}
        {rechecking && (
          <p className="batch-message" role="status">
            <span className="spinner" /> {recheckTask?.message}
            {recheckTask?.total
              ? ` · 已处理 ${recheckTask.processed || 0}/${recheckTask.total}`
              : ""}
          </p>
        )}
        {loading ? (
          <div className="skeleton-list" aria-hidden="true">
            {Array.from({ length: 5 }, (_, index) => (
              <div key={index} className="skeleton-row">
                <span className="skeleton skeleton-line" />
                <span className="skeleton skeleton-line" />
                <span className="skeleton skeleton-line" />
              </div>
            ))}
          </div>
        ) : loadError && jobs.length === 0 ? (
          <LoadError message={loadError} onRetry={() => void fetchList()} />
        ) : jobs.length === 0 ? (
          <div className="empty">
            <div className="empty-icon">
              <Icon name="star" />
            </div>
            <h3>
              {draft.q || filters.current.q
                ? "收藏中没有符合条件的岗位"
                : "还没有收藏的岗位"}
            </h3>
            <p>
              在岗位档案列表点卡片右侧的星标，或岗位详情页点「收藏」。收藏不会因为重新采集而丢失。
            </p>
          </div>
        ) : (
          <div
            ref={favListRef}
            className={`job-list${busy === "filter" ? " refreshing" : ""}`}
            tabIndex={0}
            aria-label="收藏列表（↑↓ 选择，Enter 打开岗位，S 切换收藏；方向键在列表获得焦点后生效）"
            onKeyDown={(event) => handleListKeyDown(event)}
          >
            {jobs.map((item, index) => (
              <JobCard
                key={item.id}
                item={item}
                compact
                selected={false}
                keyboardFocus={index === keyboardIndex}
                checked={selectedIds.has(item.id)}
                busy={
                  busy.startsWith(`star-${item.id}`) ||
                  busy.startsWith(`recheck-${item.id}`)
                }
                onToggleSelection={(id) => {
                  if (!busy) toggleSelection(id);
                }}
                onOpen={onOpenJob}
                onToggleStar={toggleStar}
                actions={
                  <span className="job-card-actions">
                    {/* 管线状态下拉：给未收藏岗位设状态会自动收藏（后端语义），换状态即盖新时间戳。
                        一卡一主操作（2026-12-12 批次 7C'）：其余动作收进「更多」。 */}
                    <select
                      className="pipeline-select"
                      value={item.pipeline_status || ""}
                      disabled={Boolean(busy)}
                      title="机会管线状态：标记投递进展；给未收藏的岗位设状态会自动收藏"
                      onChange={(event) =>
                        run(`pipe-${item.id}`, async () => {
                          const value = event.target.value as
                            | "interested"
                            | "applied"
                            | "interviewing"
                            | "offer"
                            | "archived"
                            | "";
                          const result = await patchJobs([item.id], {
                            pipeline_status: value,
                          });
                          // 设状态会自动收藏：后端因此起了评估 / 补齐参考就如实说（批次 4 D）。
                          toast(
                            trackedFeedback(
                              result,
                              value
                                ? `已标记为「${PIPELINE_NAMES[value]}」`
                                : "已移出管线",
                            ),
                          );
                          await load();
                          await loadReview();
                          onChange();
                        })
                      }
                    >
                      <option value="">未跟踪</option>
                      {PIPELINE_ORDER.map((status) => (
                        <option key={status} value={status}>
                          {PIPELINE_NAMES[status]}
                        </option>
                      ))}
                    </select>
                    {/* 大概无回音的岗位（2026-12-11 批次 6）：卡片带标记，在这里就能一键恢复提醒——
                        设一个几天后的截止日，到期回到待办（与今日页 / 回顾区是同一个动作）。
                        信号驱动的动作不进「更多」：它出现 = 有事要办。 */}
                    {item.quiet_days ? (
                      <button
                        type="button"
                        className="text-button"
                        disabled={Boolean(busy)}
                        title="已投递后长时间没变化，不再每天提醒。点这里继续等这家：设一个几天后的截止日，到期回到待办"
                        onClick={() =>
                          run(`remind-${item.id}`, async () => {
                            await continueFollowing(
                              [item.id],
                              `「${item.title}」`,
                              review?.quiet?.remind_days ?? 3,
                              () => {
                                void loadReview();
                                onChange();
                              },
                            );
                            await load();
                          })
                        }
                      >
                        恢复提醒
                      </button>
                    ) : null}
                    <CardMoreMenu
                      items={[
                        {
                          label: item.pipeline_due ? "改跟进" : "跟进",
                          title:
                            "设置下一步行动、截止日与求职线；到期的会出现在「今日概览」待办",
                          onClick: () => setFollowJob(item),
                        },
                        {
                          label: "话术",
                          title:
                            "生成打招呼/跟进话术并记录版本；发送仍在招聘站手动完成",
                          onClick: () => setOutreachJob(item),
                        },
                        {
                          label: "反查",
                          title: "重读源站原帖，刷新薪资与完整JD",
                          onClick: () => void recheckOne(item),
                        },
                        {
                          label: "加入横评",
                          title: "把这家公司加入横评（公司级，一次就够）",
                          onClick: () => joinCompare(item),
                        },
                      ]}
                    />
                  </span>
                }
                footer={
                  <span className="tiny-label job-follow-footer">
                    {item.pipeline_due && (
                      <b
                        className={`follow-due${isDueOverdue(item.pipeline_due) ? " overdue" : ""}`}
                        title="跟进截止日；逾期条目同时出现在「今日概览」待办"
                      >
                        截止 {item.pipeline_due}
                        {isDueOverdue(item.pipeline_due) ? "（逾期）" : ""}
                      </b>
                    )}
                    {item.pipeline_note && (
                      <span className="follow-note" title="下一步行动">
                        {item.pipeline_note}
                      </span>
                    )}
                    {item.pipeline_track && (
                      <span
                        className="follow-note"
                        title="求职线：漏斗按线分开算转化率"
                      >
                        {item.pipeline_track === "main"
                          ? "「主线」"
                          : "「转型线」"}
                      </span>
                    )}
                    {item.detail_collected_at
                      ? `反查于 ${date(item.detail_collected_at)}`
                      : "尚未反查过详情"}
                  </span>
                }
              />
            ))}
          </div>
        )}
        <Pagination
          info={info}
          label="收藏夹"
          busy={Boolean(busy)}
          onPage={(page) =>
            run("page", async () => {
              await load(undefined, page);
            })
          }
        />
        {/* 复盘数据折叠区（2026-12-06 批次 2 D7）：行动在前、列表居中、复盘垫后——
            已投递 <10 时默认收起（样本不足以支撑读表），展开仍可看归因/批次/周几与 Offer 对比。 */}
        {(() => {
          const applied = review?.totals?.applied || 0;
          const hasFunnel = Boolean(
            review?.funnel?.steps.some((step) => step.rate !== null),
          );
          const hasOffers = (review?.offers?.length || 0) > 0;
          if (!review || (!hasFunnel && !hasOffers)) return null;
          return (
            <details
              className="pipeline-analysis"
              open={applied >= 10}
            >
              <summary>
                复盘数据 · 已投递 {applied}
                {applied < 10 ? "（样本不足 10，仅供参考）" : ""} · 展开
              </summary>
              {review.funnel && hasFunnel && (
                <FunnelPanel funnel={review.funnel} />
              )}
              {hasOffers && (
                <OffersPanel
                  offers={review.offers || []}
                  onOpenJob={onOpenJob}
                  onOpenRunway={onOpenRunway}
                />
              )}
            </details>
          );
        })()}
        {followJob && (
          <PipelineFollowEditor
            job={followJob}
            onClose={() => setFollowJob(null)}
            onSaved={() => {
              void run("follow", async () => {
                await load();
              });
            }}
          />
        )}
        {outreachJob && (
          <OutreachEditor
            job={outreachJob}
            onClose={() => setOutreachJob(null)}
          />
        )}
      </section>
    </section>
  );
}
