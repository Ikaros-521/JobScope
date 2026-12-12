import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  api,
  errorMessage,
  getMergeOverview,
  getTask,
  post,
  relativeDays,
  startCompanyResearch,
  taskPollBudget,
} from "./api";
import { dismissToast, toast } from "./toast";
import { useBackendReload } from "./backendStatus";
import { LoadError } from "./ui";
import type {
  ConversationNavigation,
  Evidence,
  MergeOverview,
  PageInfo,
  Task,
} from "./api";
import { Pagination, emptyPage } from "./Pagination";
import { EvidenceCard } from "./EvidenceCard";
import {
  groupEvidenceVersions,
  versionCountLabel,
  type EvidenceGroup,
} from "./jobs/evidenceVersions";
import { CompanyMerge } from "./CompanyMerge";
import { ChatWorkspace } from "./chat/ChatWorkspace";
import { navigateTabs } from "./tabNavigation";
import {
  addCompareCompany,
  useCompareSelection,
} from "./compareSelectionStore";
import { MAX_COMPANIES } from "./compareSelectionStore";
import {
  SignalSourceChoices,
  SignalTaskResults,
  isTaskIncomplete,
  useSignalSourceSelection,
} from "./SignalSources";

// 多平台检索的渠道勾选清单（2026-12-10）：与后端 company-research 的 default_plan 同一张表，
// 改渠道清单要两边同步。默认全开，勾选记忆写 localStorage（与信号选源同一待遇）。
const RESEARCH_CHANNELS = [
  ["cninfo", "巨潮公告"],
  ["qcc", "企查查快查"],
  ["tyc", "天眼查快查"],
  ["boss", "BOSS 直聘"],
  ["zhaopin", "智联"],
  ["51job", "前程无忧"],
  ["liepin", "猎聘"],
] as const;
const CHANNELS_STORAGE_KEY = "jobscope.library-channels-v1";
// 资料库每页条数（2026-12-10）：一屏内滚时代是 50 条/页（列表自己滚，页长不占页面）；
// 回到整页滚动后 50 条约 5000px 一页太长，改回适合阅读的 20 条 + 顶部/底部双分页。
const EVIDENCE_PAGE_SIZE = 20;

// 资料行（2026-12-11 紧凑化）：主体列（公司名 + 加入横评同一行；多版本时右侧跟版本切换钮）+
// 资料卡两行（标题 / 信息源徽章 + 日期 + 类型）。article 是两列网格，子元素逐一显式指定列——
// 此前靠自动落位：带「N 个版本」副标的条目有 3~4 个子元素，资料卡被挤进 160px 的公司列、
// 标题与日期各折两行，右列只剩一行「历史版本」（实测 221px/条，单版本 95px/条）。
// 历史版本由行内状态控制：切换钮是 <summary> 外的独立按钮（summary 里不放交互元素）。
function LibraryItem({
  group,
  query,
  busy,
  extracting,
  onChooseCompany,
  onExtract,
}: {
  group: EvidenceGroup;
  query: string;
  busy: boolean;
  extracting: boolean;
  onChooseCompany: (company: string) => void;
  onExtract: (id: string) => Promise<void>;
}) {
  const item = group.latest;
  const { versions } = group;
  const [historyOpen, setHistoryOpen] = useState(false);
  return (
    <article className="library-item">
      <div className="library-side">
        <div className="library-company">
          <button
            className="company-link"
            title={item.company || undefined}
            onClick={() => onChooseCompany(item.company)}
            aria-label={`与${item.company}对话`}
          >
            <span>{item.company || "主体未知"}</span>
          </button>
        </div>
        {/* 版本合并（批次 3 D9 存量 half）：同名条目只展示最新一张，多版本可展开逐版回看。
            行上只留「N 个版本」；「最新 M/D」（采集日）收进 title——meta 行显示的是发布时间。 */}
        {versions.length > 1 && (
          <button
            type="button"
            className={`library-version-toggle${historyOpen ? " open" : ""}`}
            aria-expanded={historyOpen}
            title={`${versionCountLabel(versions)}，点击${historyOpen ? "收起" : "展开"}历史版本`}
            onClick={() => setHistoryOpen((open) => !open)}
          >
            <span className="toggle-sign" aria-hidden="true">
              ▸
            </span>
            {versions.length} 个版本
          </button>
        )}
      </div>
      <EvidenceCard dense evidence={item} query={query} />
      {historyOpen && versions.length > 1 && (
        <div className="evidence-history">
          {versions.slice(1).map((version) => (
            <EvidenceCard
              dense
              key={version.id}
              evidence={version}
              query={query}
            />
          ))}
        </div>
      )}
      {item.source === "cninfo" && item.kind === "disclosure_metadata" && (
        <div className="extraction-action">
          <button
            className="button secondary small"
            disabled={busy}
            onClick={() => void onExtract(item.id)}
          >
            {extracting ? <span className="spinner" /> : null}
            提取报告正文
          </button>
        </div>
      )}
    </article>
  );
}

export function EvidenceWorkspace({
  refreshMetadata,
  modelConfigured,
  active,
  navigation,
  onNavigateConversation,
  onOpened,
  onManageExtensions,
  onOpenCompare,
  onOpenKnowledge,
  onOpenLookup,
  onConfigureModel,
  openCompanyChat,
  openRecords,
  onOpenJob,
  onWorkshop,
}: {
  refreshMetadata: () => Promise<void>;
  modelConfigured: boolean;
  active: boolean;
  navigation?: ConversationNavigation | null;
  onNavigateConversation?: (request: ConversationNavigation) => void;
  onOpened?: (requestId: string) => void;
  onManageExtensions?: () => void;
  onConfigureModel?: () => void;
  onOpenCompare?: () => void;
  onOpenKnowledge?: () => void;
  // identity_pending 的确认出口（2026-12-10）：多平台检索遇到同名多主体时，候选点选
  // 在快查页完成（那边有结构化候选卡）；这里只提供跳转，不内嵌弹窗。
  onOpenLookup?: (company: string) => void;
  // Agent 内部动作卡的跳转出口（评估卡 → 岗位研究；工坊卡 → 简历工坊），透传给内嵌 ChatWorkspace
  onOpenJob?: (jobId: string) => void;
  onWorkshop?: (prefill: {
    jobId: string;
    company: string;
    jobTitle: string;
    instructions?: string;
  }) => void;
  // 岗位详情「公司对话」入口前移（2026-11-17）：外层带一个 {company, token} 进来，
  // token 变化即锁定该主体并切到对话页——与手动「确认公司」走同一段状态，不另开一条路径。
  openCompanyChat?: { company: string; token: number } | null;
  // 社交评价材料的直达入口（2026-12-10）：求职参考采集完成后跳「公司资料库」，锁定主体
  // 并选「自述」组——采集提示说「原文见资料库」，没有直达按钮用户找不到（用户实测反馈）。
  openRecords?: { company: string; token: number } | null;
}) {
  const [items, setItems] = useState<Evidence[]>([]);
  const [info, setInfo] = useState<PageInfo>(emptyPage);
  // 「全部资料」三组口径（2026-12-06）：岗位快照 / 公司证据 / 本机派生记录。
  const [groups, setGroups] = useState<{
    total: number;
    job_posting: number;
    company: number;
    derived: number;
  } | null>(null);
  // 公司优先（批次 3 D9 主体）：左侧公司索引 rail + 来源类型 chips。
  // 公司索引主面板（2026-12-12 批次 7D）：资料页默认落「公司索引」，同一份数据源；
  // 全量时间线降为次级视图（rail 仍在时间线里用于换公司）。
  const [railQuery, setRailQuery] = useState("");
  const [railCompanies, setRailCompanies] = useState<
    { company: string; evidence_count: number; last_evidence_at?: string | null; score?: number | null }[] | null
  >(null);
  const [recordsMode, setRecordsMode] = useState<"index" | "timeline">("index");
  const [kindGroup, setKindGroup] = useState("");
  const [kindCounts, setKindCounts] = useState<{
    disclosure: number;
    web: number;
    statement: number;
    derived: number;
    other: number;
  } | null>(null);
  const kindRef = useRef("");
  kindRef.current = kindGroup;
  const [company, setCompany] = useState("");
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState({ company: "", q: "" });
  const [chatCompany, setChatCompany] = useState("");
  const [companies, setCompanies] = useState<
    { company: string; evidence_count: number }[]
  >([]);
  const [tab, setTab] = useState<"records" | "chat" | "merge">("records");
  // 岗位详情前移入口：token 变化即锁定主体并切到对话页（与手动确认公司同一段状态）。
  const chatRequestToken = useRef(0);
  useEffect(() => {
    if (!openCompanyChat || openCompanyChat.token === chatRequestToken.current)
      return;
    chatRequestToken.current = openCompanyChat.token;
    const name = openCompanyChat.company.trim();
    if (!name) return;
    setCompany(name);
    setChatCompany(name);
    setTab("chat");
  }, [openCompanyChat]);
  // 评价材料/检索结果的落点（2026-12-10）：锁主体、切资料页选「自述」组（web_review 归此组）。
  // openRecords 直达与多平台检索结果里的「查看评价材料」共用这一段，不再各写一份；
  // kindRef 是渲染期镜像，这里显式同步再加载，避免旧 chips 参与查询。
  function lockCompanyRecords(name: string) {
    const trimmed = name.trim();
    if (!trimmed) return;
    setTab("records");
    setKindGroup("statement");
    kindRef.current = "statement";
    setCompany(trimmed);
    setSearch("");
    const values = { company: trimmed, q: "" };
    setFilter(values);
    // 这个入口是「我要看这家公司的材料」：从别页跳来，或在上方检索结果里点「查看评价材料」
    // （那时列表顶在视口下方），都无条件把资料列表顶带到眼前，不套「滚出才回顶」的规则。
    void run("search", async () => {
      await load(1, values);
      listRef.current?.scrollIntoView({ block: "start" });
    });
  }
  const recordsRequestToken = useRef(0);
  useEffect(() => {
    if (!openRecords || openRecords.token === recordsRequestToken.current)
      return;
    recordsRequestToken.current = openRecords.token;
    setRecordsMode("timeline");
    lockCompanyRecords(openRecords.company);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openRecords]);
  // 主体归并总览放父层：tab 徽标要常驻显示待审数，CompanyMerge 面板只消费/回写这一份。
  const [mergeData, setMergeData] = useState<MergeOverview | null>(null);
  const mergePending =
    mergeData?.proposals.filter((item) => item.status === "pending").length ??
    0;
  useEffect(() => {
    if (active && !mergeData)
      void getMergeOverview()
        .then(setMergeData)
        .catch(() => {});
  }, [active]); // eslint-disable-line react-hooks/exhaustive-deps
  const [busy, setBusy] = useState("");
  const [itemsLoading, setItemsLoading] = useState(true);
  // 资料列表读取失败的原因（批次 3）：此前读失败后条目为空，显示成「还没有符合条件的资料」
  const [loadError, setLoadError] = useState("");
  const request = useRef(0);
  // 当前页记忆（2026-12-09 B4）：切走再回来原位刷新，不再被打回第 1 页。
  const pageRef = useRef(1);
  const filtersRef = useRef(filter);
  filtersRef.current = filter;
  // 资料列表容器（2026-12-10 整页滚动布局）：换了一组结果（翻页/换筛选）后把它带回视野顶端。
  const listRef = useRef<HTMLElement>(null);
  // 整页滚动下没有内滚容器：在列表底部点「下一页」或点 sticky 公司索引换公司后，视口会停在
  // 原滚动位置、看到的是新列表的中段。所以导航类加载完成后滚到列表顶；列表刷新（采集后重读、
  // 提取正文后重读）与搜索框边输边搜不滚——前者要保住阅读位置，后者输入框本就在视野内。
  function revealListTop() {
    const node = listRef.current;
    // 列表顶还在视野内就不动：在页面顶端点来源 chips 或用顶部表单查询时，
    // 不该把上方控件顶出去；只有列表顶已被滚出视口（在底部翻页、点 sticky 索引换公司）才带回。
    if (node && node.getBoundingClientRect().top < 0)
      node.scrollIntoView({ block: "start" });
  }
  // 对话面板定高（2026-12-10 整页滚动布局）：对话区高度 = 视口高 − 对话区顶到页顶的实测距离
  // − 16px。原先是写死的 calc(100vh - 336px)（12-06 量的一次性魔数），上方控件区一改高度就对
  // 不上——多平台检索的入口行一加，输入框就被挤出首屏。这里量实际距离写进 --library-chat-top；
  // 上方控件区展开/收起、页签行换行时由 ResizeObserver 跟随重算。对话区自身的高度不影响它
  // 自己的顶位置，不存在反馈环。
  const chatPanelRef = useRef<HTMLDivElement>(null);
  const controlsRef = useRef<HTMLElement>(null);
  const tabsRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (tab !== "chat") return;
    const panel = chatPanelRef.current;
    const chat = panel?.querySelector<HTMLElement>(".chat-page");
    if (!panel || !chat) return;
    const measure = () => {
      const top = chat.getBoundingClientRect().top + window.scrollY;
      panel.style.setProperty("--library-chat-top", `${Math.round(top)}px`);
    };
    measure();
    window.addEventListener("resize", measure);
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    // 只盯对话区上方会变高的三块：控件面板（检索块展开/收起）、页签行（窄屏换行）、主体选择行。
    for (const node of [controlsRef.current, tabsRef.current, panel.querySelector(".company-picker")])
      if (node) observer?.observe(node);
    return () => {
      window.removeEventListener("resize", measure);
      observer?.disconnect();
    };
  }, [tab, chatCompany]);
  async function load(
    page = 1,
    values = filtersRef.current,
    reveal = false,
  ) {
    pageRef.current = page;
    const token = ++request.current;
    setItemsLoading(true);
    try {
      const params = new URLSearchParams({
        page: String(page),
        page_size: String(EVIDENCE_PAGE_SIZE),
        q: values.q,
      });
      if (values.company) params.set("company", values.company);
      if (kindRef.current) params.set("kind_group", kindRef.current);
      const data = await api<
        PageInfo & {
          evidence: Evidence[];
          groups?: {
            total: number;
            job_posting: number;
            company: number;
            derived: number;
          };
          kind_counts?: {
            disclosure: number;
            web: number;
            statement: number;
            derived: number;
            other: number;
          };
        }
      >(`/evidence?${params}`);
      if (token === request.current) {
        setItems(data.evidence);
        setInfo(data);
        setLoadError("");
        if (data.groups) setGroups(data.groups);
        if (data.kind_counts) setKindCounts(data.kind_counts);
        if (reveal) revealListTop();
      }
    } finally {
      if (token === request.current) setItemsLoading(false);
    }
  }
  // 首载 / 重试 / 后端恢复共用：失败落 loadError（条目为空时显示错误态），不再抛出
  function fetchItems() {
    return load(pageRef.current).catch((err) => {
      const message = errorMessage(err);
      setLoadError(message);
      // 已有资料时保留旧列表（错误态只在列表为空时接手），用 toast 说明这一次没刷新成
      if (items.length > 0) toast(message, "error");
    });
  }
  useBackendReload(() => {
    if (active) void fetchItems();
  });
  useEffect(() => {
    if (active) void fetchItems();
    return () => {
      request.current++;
    };
  }, [active]);
  // 公司索引 rail（D9 主体）：按资料数降序，检索词 debounce 即查；页签激活才拉。
  // railTick：多平台检索完成后 bump，让公司索引的资料计数立即跟上新入库的资料。
  const [railTick, setRailTick] = useState(0);
  useEffect(() => {
    if (!active || tab !== "records") return;
    const q = railQuery.trim();
    const timer = window.setTimeout(() => {
      void api<{ companies: { company: string; evidence_count: number }[] }>(
        `/companies?q=${encodeURIComponent(q)}&page_size=100&order=count`,
      )
        .then((data) => setRailCompanies(data.companies))
        .catch(() => setRailCompanies([]));
    }, 250);
    return () => window.clearTimeout(timer);
  }, [railQuery, active, tab, railTick]);

  // 来源类型 chips 切换（D9 主体）：与公司/关键词筛选叠加，重查第一页。
  function applyKindGroup(group: string) {
    setKindGroup(group);
    // kindRef 是渲染期镜像：setKindGroup 之后同一次事件里它还是旧值，load 拿它拼 kind_group
    // 就会查到「上一个 chip」的数据——高亮与列表差一拍（2026-12-06 上线起即如此，2026-12-10
    // 整页滚动验收逐 chip 核对「计数=条数」时暴露）。这里显式同步再加载，与 lockCompanyRecords 同款。
    kindRef.current = group;
    void run("kind", () => load(1, filtersRef.current, true));
  }

  // rail 点选公司：复用既有 filter.company 作用域（与顶部表单同一状态）。
  function pickRailCompany(name: string) {
    setCompany(name);
    setSearch("");
    const values = { company: name, q: "" };
    setFilter(values);
    void run("search", () => load(1, values, true));
  }

  // 公司索引主面板（2026-12-12 批次 7D）：点公司进时间线看它的资料（不锁来源组，
  // 与 rail 点选同语义）；「按时间线看全部」清掉公司作用域回到平铺。
  function openCompanyRecords(name: string) {
    setRecordsMode("timeline");
    pickRailCompany(name);
  }
  function openTimelineAll() {
    setRecordsMode("timeline");
    if (filter.company || filter.q) {
      setCompany("");
      setSearch("");
      const values = { company: "", q: "" };
      setFilter(values);
      void run("search", () => load(1, values, true));
    }
  }

  useEffect(() => {
    if (!active) return;
    const q = search.trim();
    if (q === filtersRef.current.q) return;
    const timer = window.setTimeout(() => {
      const values = { company: filtersRef.current.company, q };
      setFilter(values);
      void run("search", () => load(1, values));
    }, 300);
    return () => window.clearTimeout(timer);
  }, [search, active]);
  useEffect(() => {
    let active = true;
    const timer = window.setTimeout(() => {
      void api<{ companies: typeof companies }>(
        `/companies?q=${encodeURIComponent(company)}&page_size=20`,
      )
        .then((data) => {
          if (active) setCompanies(data.companies);
        })
        .catch(() => {
          if (active) setCompanies([]);
        });
    }, 200);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [company]);
  async function run(key: string, action: () => Promise<void>) {
    setBusy(key);
    try {
      await action();
    } catch (err) {
      toast((err as Error).message, "error");
    } finally {
      setBusy("");
    }
  }
  // 多平台检索（2026-12-10）：资料库直发一键调研——检索渠道（公告/快查/岗位）与信号源
  // 全部做成勾选，一个按钮发起；后台单线程串行跑（POST /company-research），任务列表随
  // 轮询渐进刷新；收尾自动重算并刷新资料列表与公司索引。选源记忆与详情页 SignalCollector /
  // 横评页补数据同一份（localStorage），三处入口口径一致。执行形态参照横评页 collectCompanyData。
  const signalSelection = useSignalSourceSelection();
  const [researching, setResearching] = useState(false);
  const [researchTasks, setResearchTasks] = useState<Task[]>([]);
  // 空态「为这家公司采集资料」按钮的落点：展开检索块并滚到眼前（details.open 直改）。
  const researchRef = useRef<HTMLDetailsElement>(null);
  const researchLeft = researchTasks.filter(
    (task) => task.status === "running" || task.status === "pending",
  ).length;
  // 检索渠道勾选（2026-12-10）：默认全开，记忆写 localStorage（与信号选源同一待遇，
  // 回来不丢勾选）。旧「检索巨潮公告」独立按钮并入此处，不再单发。
  const [channelSelection, setChannelSelection] = useState<string[]>(() => {
    try {
      const known: readonly string[] = RESEARCH_CHANNELS.map(([id]) => id);
      const saved = JSON.parse(
        localStorage.getItem(CHANNELS_STORAGE_KEY) || "null",
      ) as string[] | null;
      if (Array.isArray(saved) && saved.length)
        return saved.filter((id) => known.includes(id));
    } catch {
      /* 存储不可用就退化为默认全开 */
    }
    return RESEARCH_CHANNELS.map(([id]) => id);
  });
  function toggleChannel(id: string) {
    setChannelSelection((previous) => {
      const next = previous.includes(id)
        ? previous.filter((value) => value !== id)
        : [...previous, id];
      try {
        localStorage.setItem(CHANNELS_STORAGE_KEY, JSON.stringify(next));
      } catch {
        /* 忽略 */
      }
      return next;
    });
  }
  async function runCompanyResearch() {
    const target = company.trim();
    if (
      !target ||
      researching ||
      signalSelection.loading ||
      signalSelection.error
    )
      return;
    // 发起即取消付费勾选（防后续误触计费）；非付费勾选保留并随 setSelected 写入选源记忆。
    signalSelection.setSelected(
      signalSelection.selected.filter(
        (id) => signalSelection.sources?.[id].tier !== "paid",
      ),
    );
    setResearching(true);
    setResearchTasks([]);
    const progressToast = toast(
      `正在为「${target}」跑多平台检索（所选渠道与信号来源），约需几分钟…`,
      "notice",
      true,
    );
    try {
      const started = await startCompanyResearch(
        target,
        10,
        [...signalSelection.selected],
        [...channelSelection],
      );
      setResearchTasks(started.tasks);
      const results = await Promise.all(
        started.tasks.map(async (initial) => {
          try {
            // 排队等浏览器的轮次不计入 900 轮上限（taskPollBudget）：批量研究时浏览器类任务
            // 先排队是正常现象，位次与取消入口在顶栏「浏览器队列」芯片里。
            const budget = taskPollBudget(900);
            let latest: Task | null = null;
            while (budget.tick(latest)) {
              await new Promise((resolve) =>
                setTimeout(resolve, budget.delay(latest, 2000)),
              );
              const { task } = await getTask(initial.id);
              latest = task;
              setResearchTasks((previous) =>
                previous.map((item) => (item.id === task.id ? task : item)),
              );
              if (task.status !== "running" && task.status !== "pending")
                return task;
            }
            return {
              ...initial,
              status: "failed",
              message: "等待超时，请稍后刷新查看后台最终结果。",
            };
          } catch (err) {
            return {
              ...initial,
              status: "failed",
              message: `读取执行结果失败：${(err as Error).message}`,
            };
          }
        }),
      );
      setResearchTasks(results);
      // identity_pending 是宁缺毋滥的待确认闸门：同名多主体没确认前不落数据，它有
      // 自己的「去快查确认」入口，不算进失败红 toast（口径同横评页）。skipped 是按
      // 规则主动不执行（未配置模型等），同理不算——口径见 SignalSources.isTaskIncomplete。
      const failed = results.filter((task) => isTaskIncomplete(task.status));
      await Promise.all([load(pageRef.current), refreshMetadata()]);
      setRailTick((tick) => tick + 1);
      toast(
        failed.length
          ? `「${target}」有 ${failed.length} 个渠道未完整完成，请展开执行结果查看原因。`
          : `「${target}」多平台检索完成，资料已入库并重算求职参考。`,
        failed.length ? "error" : "notice",
      );
    } catch (err) {
      toast(`检索或读取结果未完成：${(err as Error).message}`, "error");
    } finally {
      dismissToast(progressToast);
      setResearching(false);
    }
  }
  function chooseCompany(value: string) {
    setCompany(value);
    setChatCompany(value);
    setTab("chat");
  }
  // 横评已选列表是全站共享 store：这里加入后切到「数据分析」就能看到，留在本页可继续连加多家。
  const compareSelected = useCompareSelection();
  function joinCompare(name: string) {
    const trimmed = name.trim();
    if (!trimmed) {
      toast("这家公司没有名称，无法加入横评。");
      return;
    }
    const result = addCompareCompany(trimmed);
    if (result === "exists") {
      toast("这家公司已在横评列表里。");
      return;
    }
    if (result === "full") {
      toast(`横评最多 ${MAX_COMPANIES} 家，先在数据分析页移除几家再加入。`);
      return;
    }
    toast(
      `已加入横评（${compareSelected.length + 1} 家）`,
      "notice",
      false,
      onOpenCompare ? { label: "去横评", onClick: onOpenCompare } : undefined,
    );
  }
  // 公告索引条目的「提取报告正文」（cninfo disclosure_metadata）：提取后重读当前页。
  function extractReport(id: string) {
    return run(id, async () => {
      const result = await post<{
        pages: number;
        total_pages: number;
        truncated: boolean;
      }>(`/evidence/${encodeURIComponent(id)}/extract`);
      toast(
        `已提取 ${result.pages}/${result.total_pages} 页${result.truncated ? "，报告已截断，请核对覆盖范围" : ""}`,
      );
      await load(info.page);
    });
  }
  const navigationSeen = useRef("");
  useEffect(() => {
    if (
      !active ||
      !navigation ||
      navigation.scope.kind !== "company" ||
      navigationSeen.current === navigation.requestId
    )
      return;
    navigationSeen.current = navigation.requestId;
    chooseCompany(navigation.scope.company);
  }, [active, navigation]);
  return (
    <>
      <section className="page-intro compact">
        <h1 className="sr-only">公司资料库</h1>
      </section>
      <section className="paper-panel evidence-library-controls" ref={controlsRef}>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const values = { company: company.trim(), q: search.trim() };
            setFilter(values);
            setChatCompany(values.company);
            void run("search", () => load(1, values, true));
          }}
        >
          <div className="library-company-field">
            <span className="label-help">
              <label className="field-label" htmlFor="evidence-company">
                公司主体（精确匹配）
              </label>
              <span
                className="help-dot"
                title="需输入资料库中的完整公司名；按关键词搜正文请用「全部资料」页签。"
              >
                ?
              </span>
            </span>
            <input
              id="evidence-company"
              list="known-companies"
              value={company}
              onChange={(event) => setCompany(event.target.value)}
              placeholder="输入或选择已保存的公司"
              maxLength={300}
            />
            <datalist id="known-companies">
              {companies.map((item) => (
                <option value={item.company} key={item.company}>
                  {item.evidence_count} 条证据
                </option>
              ))}
            </datalist>
          </div>
          <button
            className="button secondary"
            type="submit"
            disabled={Boolean(busy)}
          >
            {busy === "search" ? <span className="spinner" /> : null}查询资料
          </button>
          <div className="library-scope">
            <span>
              资料筛选：{filter.company || "全部公司"}
              {filter.q && ` · ${filter.q}`}
            </span>
            {(filter.company || filter.q) && (
              <button
                className="text-button"
                type="button"
                onClick={() => {
                  setCompany("");
                  setSearch("");
                  const values = { company: "", q: "" };
                  setFilter(values);
                  void run("search", () => load(1, values, true));
                }}
              >
                清除筛选
              </button>
            )}
            <span
              className="help-dot"
              title="品牌、集团和子公司不自动合并；同一主体的不同写法在「主体归并」页签合并。"
            >
              ?
            </span>
          </div>
        </form>
        {/* 多平台检索（2026-12-10）：检索新/旧公司时直接勾选渠道与信号源一键发起，
            不再绕道岗位详情或横评页；原「检索巨潮公告」独立按钮并入渠道勾选。 */}
        <details className="library-research" ref={researchRef}>
          <summary>
            多平台检索{company.trim() ? `「${company.trim()}」` : ""}
            · 渠道 {channelSelection.length}/{RESEARCH_CHANNELS.length} · 信号源{" "}
            {signalSelection.selected.length}
            {researching ? <span className="spinner" aria-hidden="true" /> : null}
          </summary>
          <p className="tiny-label">
            勾选要跑的检索渠道与附加信号来源，一个按钮发起：逐项后台串行执行，采完自动重算求职参考。手动勾选类来源单独发起、占用项目浏览器；同名多主体会先请你确认主体再落数据。
          </p>
          <div
            className="library-channel-chips"
            role="group"
            aria-label="检索渠道"
          >
            {RESEARCH_CHANNELS.map(([id, label]) => (
              <label
                key={id}
                className={`library-channel-chip${channelSelection.includes(id) ? " active" : ""}`}
              >
                <input
                  type="checkbox"
                  checked={channelSelection.includes(id)}
                  disabled={researching}
                  onChange={() => toggleChannel(id)}
                />
                {label}
              </label>
            ))}
          </div>
          {signalSelection.loading ? (
            <p className="tiny-label">正在读取信号来源清单…</p>
          ) : signalSelection.error ? (
            <p className="tiny-label">
              信号来源清单读取失败：{signalSelection.error}
            </p>
          ) : null}
          <SignalSourceChoices
            sources={signalSelection.sources ?? {}}
            selected={signalSelection.selected}
            onChange={signalSelection.setSelected}
            disabled={researching}
          />
          <div className="library-research-actions">
            <button
              className="button primary"
              type="button"
              disabled={
                !company.trim() ||
                researching ||
                signalSelection.loading ||
                Boolean(signalSelection.error) ||
                (!channelSelection.length && !signalSelection.selected.length)
              }
              title={
                !channelSelection.length && !signalSelection.selected.length
                  ? "渠道与信号来源至少勾一项再发起"
                  : undefined
              }
              onClick={() => void runCompanyResearch()}
            >
              {researching ? <span className="spinner" /> : null}
              {researching ? "检索中…" : "发起多平台检索"}
            </button>
            {researching && researchTasks.length ? (
              <span className="tiny-label" aria-live="polite">
                后台执行中，已完成 {researchTasks.length - researchLeft}/
                {researchTasks.length} 步
              </span>
            ) : null}
          </div>
          <SignalTaskResults
            tasks={researchTasks}
            onConfirmIdentity={onOpenLookup}
            onOpenLibrary={lockCompanyRecords}
          />
        </details>
      </section>
      <div
        className="management-tabs"
        ref={tabsRef}
        role="tablist"
        aria-label="公司资料库内容"
        onKeyDown={navigateTabs}
      >
        <button
          id="library-records-tab"
          role="tab"
          aria-controls="library-records-panel"
          tabIndex={tab === "records" ? 0 : -1}
          aria-selected={tab === "records"}
          onClick={() => setTab("records")}
        >
          全部资料 <span>{info.total}</span>
        </button>
        <button
          id="library-chat-tab"
          role="tab"
          aria-controls="library-chat-panel"
          tabIndex={tab === "chat" ? 0 : -1}
          aria-selected={tab === "chat"}
          onClick={() => setTab("chat")}
        >
          公司对话{chatCompany && <span>{chatCompany}</span>}
        </button>
        <button
          id="library-merge-tab"
          role="tab"
          aria-controls="library-merge-panel"
          tabIndex={tab === "merge" ? 0 : -1}
          aria-selected={tab === "merge"}
          onClick={() => setTab("merge")}
        >
          主体归并{mergePending > 0 && <span>{mergePending}</span>}
        </button>
      </div>
      {/* 公司优先（批次 3 D9 主体 + 2026-12-12 批次 7D）：资料页默认落「公司索引」主面板
          （按公司聚合：资料数 / 参考分 / 最后采集，加入横评每公司一次）；全量时间线降为
          次级视图（rail 仍在时间线里用于换公司）。 */}
      <div
        hidden={tab !== "records"}
        id="library-records-panel"
        role="tabpanel"
        aria-labelledby="library-records-tab"
      >
        {recordsMode === "index" ? (
          <section className="paper-panel library-index" aria-label="公司索引">
            <div className="section-heading library-toolbar">
              <div className="library-toolbar-title">
                <h2>公司索引</h2>
                <p className="tiny-label" aria-live="polite">
                  {(railCompanies ?? []).length > 0
                    ? `${(railCompanies ?? []).length} 家有资料的公司 · 按资料数排`
                    : "按公司看资料：资料数、参考分与最后采集"}
                </p>
              </div>
              <div className="library-search">
                <label className="sr-only" htmlFor="library-index-search">
                  检索公司
                </label>
                <input
                  id="library-index-search"
                  value={railQuery}
                  onChange={(event) => setRailQuery(event.target.value)}
                  placeholder="输入公司名，立即过滤"
                  maxLength={120}
                />
              </div>
            </div>
            {railCompanies === null ? (
              <div className="loading-state">
                <span className="spinner" /> 正在读取公司索引…
              </div>
            ) : railCompanies.length === 0 ? (
              <div className="empty">
                <h3>{railQuery ? `没有匹配「${railQuery}」的公司` : "还没有按公司归档的资料"}</h3>
                <p>采集或导入的资料会按公司主体归档；也可以按时间线直接浏览全部资料。</p>
                <div className="today-empty-actions">
                  <button
                    type="button"
                    className="button secondary"
                    onClick={() => openTimelineAll()}
                  >
                    按时间线看全部资料
                  </button>
                </div>
              </div>
            ) : (
              <ul className="library-index-grid">
                {railCompanies.map((item) => (
                  <li key={item.company} className="library-index-card">
                    <button
                      type="button"
                      className="library-index-name"
                      title={`查看${item.company}的资料`}
                      onClick={() => openCompanyRecords(item.company)}
                    >
                      {item.company}
                    </button>
                    <div className="library-index-meta">
                      <span>{item.evidence_count.toLocaleString()} 条资料</span>
                      <span className={item.score == null ? "muted" : ""}>
                        {item.score == null ? "参考分未算" : `参考分 ${Math.round(item.score)}`}
                      </span>
                      <span className="muted">
                        {item.last_evidence_at
                          ? `最后采集 ${relativeDays(item.last_evidence_at)}`
                          : ""}
                      </span>
                    </div>
                    <div className="library-index-actions">
                      <button
                        type="button"
                        className="text-button"
                        onClick={() => openCompanyRecords(item.company)}
                      >
                        查看资料
                      </button>
                      <button
                        type="button"
                        className="text-button library-compare-add"
                        disabled={compareSelected.includes(item.company.trim())}
                        onClick={() => joinCompare(item.company)}
                      >
                        {compareSelected.includes(item.company.trim())
                          ? "已加入横评"
                          : "加入横评"}
                      </button>
                    </div>
                  </li>
                ))}
              </ul>
            )}
            {railCompanies !== null && railCompanies.length > 0 && (
              <button
                type="button"
                className="text-button library-index-all"
                onClick={() => openTimelineAll()}
              >
                按时间线看全部资料
                <span aria-hidden="true">→</span>
              </button>
            )}
          </section>
        ) : (
          <div className="library-workspace">
        <aside className="library-rail" aria-label="公司索引">
          <input
            className="library-rail-search"
            value={railQuery}
            onChange={(event) => setRailQuery(event.target.value)}
            placeholder="检索公司…"
            maxLength={120}
            aria-label="检索公司索引"
          />
          <ul className="library-rail-list">
            <li>
              <button
                type="button"
                className={`library-rail-item${filter.company === "" ? " active" : ""}`}
                onClick={() => {
                  if (!filter.company) return;
                  setCompany("");
                  setSearch("");
                  const values = { company: "", q: "" };
                  setFilter(values);
                  void run("search", () => load(1, values, true));
                }}
              >
                全部公司
              </button>
            </li>
            {(railCompanies ?? [])
              .filter((item) => item.company !== filter.company)
              .map((item) => (
                <li key={item.company}>
                  <button
                    type="button"
                    className="library-rail-item"
                    title={`${item.evidence_count} 条资料`}
                    onClick={() => pickRailCompany(item.company)}
                  >
                    <span className="library-rail-name">{item.company}</span>
                    <span className="tiny-label">{item.evidence_count}</span>
                  </button>
                </li>
              ))}
          </ul>
        </aside>
        <section
          ref={listRef}
          className={`paper-panel evidence-library-list${itemsLoading && items.length ? " refreshing" : ""}`}
        >
        {/* 头部工具条（2026-12-11 紧凑化）：标题 + 条数说明 + 搜索框一行，来源 chips + 分页一行。
            原先搜索框上方独占一行 label、下方说明在 330px 宽里折两行，再加 chips 行与分页行，
            面板顶到第一条资料之间占 245px。搜索 label 改为仅读屏可见，提示由占位符承担。 */}
        <div className="section-heading library-toolbar">
          <div className="library-toolbar-title">
            <button
              type="button"
              className="text-button library-back-index"
              title="回到按公司聚合的公司索引"
              onClick={() => setRecordsMode("index")}
            >
              ← 公司索引
            </button>
            <h2>{filter.company ? filter.company : "全部资料"}</h2>
            <p className="tiny-label" aria-live="polite">
              {filter.q
                ? `「${filter.q}」命中 ${info.total} 条资料`
                : groups
                  ? // 页头数字与下方列表同一作用域（2026-12-10）：筛了公司 groups 就是该公司的
                    // 三组分解（后端随 company 参数），不筛是全库口径——与今日概览对账。
                    // 说明紧挨 h2，未筛公司时不再重复「全部资料」四字。
                    `${filter.company ? `「${filter.company}」资料 ` : ""}${groups.total.toLocaleString()} 条：岗位快照 ${groups.job_posting.toLocaleString()} · 公司证据 ${groups.company.toLocaleString()} · 本机派生 ${groups.derived.toLocaleString()}`
                  : `共 ${info.total} 条资料 · 搜索覆盖标题与正文`}
            </p>
          </div>
          <div className="library-search">
            {/* 公司作用域内加入横评只此一处（2026-12-12 批次 7D）：此前每条资料行都带一个
                「加入横评」——同一家公司 30 条资料就是 30 个一样的按钮。 */}
            {filter.company.trim() !== "" && (
              <button
                type="button"
                className="text-button library-compare-add"
                disabled={compareSelected.includes(filter.company.trim())}
                onClick={() => joinCompare(filter.company)}
              >
                {compareSelected.includes(filter.company.trim())
                  ? "已加入横评"
                  : "加入横评"}
              </button>
            )}
            <label className="sr-only" htmlFor="evidence-text-search">
              搜索标题与内容
            </label>
            <div className="library-search-field">
              <input
                id="evidence-text-search"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder={
                  filter.company
                    ? `在${filter.company}内搜索`
                    : "输入关键词，立即搜索"
                }
                maxLength={200}
              />
              {busy === "search" ? (
                <span className="spinner" aria-hidden="true" />
              ) : (
                search && (
                  <button
                    className="text-button"
                    type="button"
                    onClick={() => setSearch("")}
                  >
                    清空
                  </button>
                )
              )}
            </div>
          </div>
        </div>
        <div className="library-filter-row">
          <div className="library-kind-chips" role="group" aria-label="来源类型筛选">
            {(
              [
                ["disclosure", "公告"],
                ["web", "网页企业信息"],
                ["statement", "平台自述"],
                ["derived", "本机计算"],
                ["other", "其他"],
              ] as const
            ).map(([value, label]) => (
              <button
                key={value}
                type="button"
                className={`library-kind-chip${kindGroup === value ? " active" : ""}`}
                disabled={busy === "kind"}
                title={`只看${label}；计数随当前公司/关键词过滤`}
                onClick={() => applyKindGroup(kindGroup === value ? "" : value)}
              >
                {label} <b>{kindCounts ? kindCounts[value].toLocaleString() : "—"}</b>
              </button>
            ))}
          </div>
          <Pagination
            info={info}
            label="全部资料"
            busy={Boolean(busy)}
            onPage={(page) =>
              void run("page", () => load(page, filtersRef.current, true))
            }
          />
        </div>
        {itemsLoading && !items.length ? (
          <div className="loading-state">
            <span className="spinner" />
            正在读取全部资料…
          </div>
        ) : loadError && !items.length ? (
          <LoadError message={loadError} onRetry={() => void fetchItems()} />
        ) : items.length ? (
          groupEvidenceVersions(items).map((group) => (
            <LibraryItem
              key={group.key}
              group={group}
              query={filter.q}
              busy={Boolean(busy)}
              extracting={busy === group.latest.id}
              onChooseCompany={chooseCompany}
              onExtract={extractReport}
            />
          ))
        ) : (
          <div className="empty">
            <h3>
              {filter.q
                ? `标题和正文里没有「${filter.q}」`
                : "还没有符合条件的资料"}
            </h3>
            <p>
              {filter.q
                ? "关键词按空格拆分，需同时命中；也可清除筛选查看全部来源，或用上方「多平台检索」采集资料"
                : "调整筛选条件，或用上方「多平台检索」为这家公司采集资料"}
            </p>
            {/* 采集入口并入折叠块后，新公司查空没有可见出路（2026-12-10 用户实测
                「点查询没反应」）：空态直接给动作按钮，展开上方多平台检索并滚到眼前。 */}
            {filter.company ? (
              <button
                type="button"
                className="button secondary small"
                onClick={() => {
                  if (researchRef.current) {
                    researchRef.current.open = true;
                    researchRef.current.scrollIntoView({
                      behavior: "smooth",
                      block: "nearest",
                    });
                    researchRef.current
                      .querySelector<HTMLElement>(".library-research-actions .button")
                      ?.focus();
                  }
                }}
              >
                为「{filter.company}」采集资料
              </button>
            ) : null}
          </div>
        )}
        {/* 底部分页（2026-12-10 随整页滚动布局还原）：一屏内滚时代它被移除（顶部一份常驻可见），
            回到整页滚动后在列表末尾就能翻页，不必滚回顶部；单页结果不出。 */}
        {items.length > 0 && info.pages > 1 ? (
          <Pagination
            info={info}
            label="全部资料底部"
            busy={Boolean(busy)}
            onPage={(page) =>
              void run("page", () => load(page, filtersRef.current, true))
            }
          />
        ) : null}
        </section>
          </div>
        )}
      </div>
      <div
        hidden={tab !== "chat"}
        id="library-chat-panel"
        className="library-chat-panel"
        ref={chatPanelRef}
        role="tabpanel"
        aria-labelledby="library-chat-tab"
      >
        <section className="paper-panel company-picker">
          <div className="company-picker-row">
            <span className="label-help">
              <label className="field-label" htmlFor="chat-company-select">
                对话主体（精确匹配）
              </label>
              <span
                className="help-dot"
                title="切换主体会另开新会话，之前的会话仍保留在左侧列表；资料筛选不会改变已锁定的对话范围。"
              >
                ?
              </span>
            </span>
            <input
              id="chat-company-select"
              list="known-companies"
              value={company}
              onChange={(event) => setCompany(event.target.value)}
              placeholder="输入资料库中的精确公司名称"
              maxLength={300}
            />
            <button
              className="button secondary"
              disabled={!company.trim() || company.trim() === chatCompany}
              onClick={() => setChatCompany(company.trim())}
            >
              确认公司
            </button>
          </div>
          {chatCompany && (
            <span className="company-scope-chip">
              <span>已锁定</span>
              <strong>{chatCompany}</strong>
            </span>
          )}
        </section>
        {tab === "chat" && (
          <ChatWorkspace
            key={chatCompany || "unselected"}
            scope={{ kind: "company", company: chatCompany }}
            modelConfigured={modelConfigured}
            onConfigureModel={onConfigureModel}
            navigation={
              navigation?.scope.kind === "company" &&
              navigation.scope.company === chatCompany
                ? navigation
                : null
            }
            onNavigateConversation={onNavigateConversation}
            onOpened={onOpened}
            onManageExtensions={onManageExtensions}
            onOpenKnowledge={onOpenKnowledge}
            onOpenJob={onOpenJob}
            onWorkshop={onWorkshop}
          />
        )}
      </div>
      <div
        hidden={tab !== "merge"}
        id="library-merge-panel"
        role="tabpanel"
        aria-labelledby="library-merge-tab"
      >
        {tab === "merge" && (
          <CompanyMerge data={mergeData} onUpdated={setMergeData} />
        )}
      </div>
    </>
  );
}
