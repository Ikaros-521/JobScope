import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import {
  computeReliability,
  getCompareCompanies,
  getCompanyLayers,
  getReliability,
  getTask,
  startCompanyResearch,
  taskPollBudget,
} from "./api";
import type {
  CompareCompany,
  CompareLayer,
  CompareLayers,
  ReliabilityReport,
  Task,
} from "./api";
import { toast, dismissToast } from "./toast";
import { LoadError } from "./ui";
import { useBackendReload } from "./backendStatus";
import {
  addCompareCompany,
  removeCompareCompany,
  useCompareSelection,
} from "./compareSelectionStore";
import { MAX_COMPANIES } from "./compareSelectionStore";
import { EChart } from "./EChart";
import type { ChartOption } from "./EChart";
import {
  SignalSourceChoices,
  SignalTaskResults,
  isTaskIncomplete,
  signalTaskNames,
  useSignalSourceSelection,
} from "./SignalSources";

// 六维的固定顺序与中文标签，与后端 rubric.DIMENSIONS 对齐；雷达图与明细表共用。
// 「公司稳定性」评的是公司主体经营稳定（成立年限/参保/涉诉），不是这份工作的稳定性。
const DIMENSIONS: [key: string, label: string][] = [
  ["stability", "公司稳定性"],
  ["pay", "薪资待遇"],
  ["operations", "实际经营"],
  ["people", "人员情况"],
  ["professional", "专业性"],
  ["industry", "行业前景"],
];
const PALETTE = [
  "#3b82f6",
  "#10b981",
  "#f59e0b",
  "#8b5cf6",
  "#ef4444",
  "#06b6d4",
  "#ec4899",
  "#84cc16",
];

type LayerRow = CompareLayers & { company: string };
// 多平台检索的渠道短名（与后端 company-research 的 plan 一致），轮询汇总时给用户看。
// job_details 是收尾步：boss/智联有列表缺口时逐条补读完整 JD（渠道任务之后追加）。
const CHANNEL_NAMES: Record<string, string> = {
  cninfo: "巨潮公告",
  boss: "BOSS直聘",
  zhaopin: "智联",
  "51job": "前程无忧",
  liepin: "猎聘",
  job_details: "完整JD补读",
  ...signalTaskNames,
};

function tone(score: number) {
  const clamped = Math.max(0, Math.min(100, score));
  return `hsl(168 32% ${Math.round(64 - (clamped / 100) * 38)}%)`;
}
function shortName(name: string) {
  return name.length > 10 ? `${name.slice(0, 9)}…` : name;
}
function num(value: number) {
  return Math.round(value * 10) / 10;
}
function fmt(value: number) {
  return Math.round(value).toLocaleString("zh-CN");
}
function date(value: string) {
  return new Date(value).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
function findingData(
  report: ReliabilityReport | null | undefined,
  rule: string,
): Record<string, number> | undefined {
  for (const dim of report?.dimensions ?? []) {
    const found = dim.findings.find((item) => item.rule === rule);
    if (found?.data) return found.data;
  }
  return undefined;
}
function dimScore(report: ReliabilityReport | null | undefined, key: string) {
  return (
    report?.dimensions.find((item) => item.dimension === key)?.score ?? null
  );
}
function layerKeyOf(layer: CompareLayer) {
  return `${layer.role}|${layer.experience}|${layer.education}`;
}
function layerLabel(layer: CompareLayer) {
  return `${layer.role} · ${layer.experience} · ${layer.education}`;
}
// 同层薪资的入图门槛档位：本地库样本薄时换宽松档看得到中位数。只影响本页哪些层入图，
// 数据与报告完全同源；报告出分门槛固定（后端 limits.py），不受这里选择影响。
const GATE_PRESETS = {
  loose: { label: "宽松（本公司 ≥1 条 · 同层 ≥2 条）", own: 1, city: 2 },
  standard: { label: "标准（本公司 ≥2 条 · 同层 ≥5 条）", own: 2, city: 5 },
  strict: { label: "严格（本公司 ≥3 条 · 同层 ≥10 条）", own: 3, city: 10 },
} as const;
type GatePreset = keyof typeof GATE_PRESETS;
function loadGatePreset(): GatePreset {
  try {
    const saved = localStorage.getItem("jobscope.compare-gate");
    return saved === "loose" || saved === "strict" ? saved : "standard";
  } catch {
    return "standard";
  }
}

export function CompanyCompare() {
  const signalSelection = useSignalSourceSelection();
  const [collectionResults, setCollectionResults] = useState<
    Record<string, Task[]>
  >({});
  const [query, setQuery] = useState("");
  const [suggestions, setSuggestions] = useState<CompareCompany[]>([]);
  const [searching, setSearching] = useState(false);
  const [searchOpen, setSearchOpen] = useState(false);
  const [highlight, setHighlight] = useState(0);
  const searchBox = useRef<HTMLDivElement>(null);
  // 已选列表放共享 store（localStorage 持久化）：本页切走再回来不丢，公司资料库的「加入横评」也写同一份。
  const selected = useCompareSelection();
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const [reports, setReports] = useState<
    Record<string, ReliabilityReport | null>
  >({});
  const [layers, setLayers] = useState<Record<string, LayerRow>>({});
  // 岗位构成/分层图的数据在途时给出提示，避免图表区被误读成「没有已保存岗位」
  const [layersLoading, setLayersLoading] = useState(false);
  const [layerKey, setLayerKey] = useState("");
  // 同层薪资入图门槛档位：随会话存 localStorage，切页/刷新保留（与已选公司列表同一持久化策略）。
  const [gatePreset, setGatePreset] = useState<GatePreset>(loadGatePreset);
  const gateRef = useRef(GATE_PRESETS[gatePreset]);
  gateRef.current = GATE_PRESETS[gatePreset];
  function changeGatePreset(value: GatePreset) {
    setGatePreset(value);
    try {
      localStorage.setItem("jobscope.compare-gate", value);
    } catch {
      /* 隐私模式写失败只留在内存 */
    }
  }
  const [computing, setComputing] = useState(false);
  const [progress, setProgress] = useState("");
  // 正在补数据的公司（一次一家：后端多平台检索串行跑 7 渠道，多家并发会同时开多个浏览器抢资源）。
  const [collecting, setCollecting] = useState<string | null>(null);
  // 一键补数据的批次进度（多家串行逐家复用 collectCompanyData，i/n 显示在按钮上）。
  const [batchProgress, setBatchProgress] = useState<{
    index: number;
    total: number;
  } | null>(null);

  useEffect(() => {
    let active = true;
    setSearching(true);
    const timer = window.setTimeout(() => {
      getCompareCompanies(query.trim())
        .then((data) => {
          if (active) {
            setSuggestions(data.companies);
            setSearching(false);
          }
        })
        .catch(() => {
          if (active) {
            setSuggestions([]);
            setSearching(false);
          }
        });
    }, 250);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [query]);

  // 点到检索框外部就收起浮层；mousedown 阶段判断，点击结果项时不会先被 blur 吃掉。
  useEffect(() => {
    const onDocMouseDown = (event: MouseEvent) => {
      if (
        searchBox.current &&
        !searchBox.current.contains(event.target as Node)
      )
        setSearchOpen(false);
    };
    document.addEventListener("mousedown", onDocMouseDown);
    return () => document.removeEventListener("mousedown", onDocMouseDown);
  }, []);
  useEffect(() => {
    setHighlight(0);
  }, [suggestions]);

  // 后端恢复后的重取信号（批次 3）：断连期间读失败的报告记成了 null、分层被清空，
  // 不重取会一直显示成「还没有可绘制的维度分」，直到手动重选。
  const [recoverTick, setRecoverTick] = useState(0);
  // 读失败的范围（批次 3）：参考报告 / 岗位分层「没读到」时不许下「都还没有维度分、去补采」
  // 的结论——那是读取失败，不是没有数据；读失败的公司也不进「一键补数据」的目标，
  // 否则会对其实已有报告的公司白发起一轮多平台检索。
  const [reportFailures, setReportFailures] = useState<string[]>([]);
  const [layersFailed, setLayersFailed] = useState(false);
  // 丢掉读失败的记账并重取：错误态的「重试」与后端恢复共用
  const retryReads = useCallback(() => {
    // null = 没有报告或读失败，分不出来，一并清掉重读（确实没有的再读一次也很便宜）
    setReports((prev) =>
      Object.fromEntries(
        Object.entries(prev).filter(([, value]) => value !== null),
      ),
    );
    setRecoverTick((value) => value + 1);
  }, []);
  // 岗位分层概要随所选公司/门槛档位变化重取：薪资对比按 职类×经验×学历 分层，不依赖参考报告是否生成。
  useEffect(() => {
    if (!selected.length) {
      setLayers({});
      setLayersLoading(false);
      setLayersFailed(false);
      return;
    }
    let active = true;
    setLayersLoading(true);
    const gate = {
      own_min: GATE_PRESETS[gatePreset].own,
      city_min: GATE_PRESETS[gatePreset].city,
    };
    const timer = window.setTimeout(() => {
      getCompanyLayers(selected, gate)
        .then((data) => {
          if (active) {
            setLayersFailed(false);
            setLayers(
              Object.fromEntries(
                data.companies.map((row) => [row.company, row]),
              ),
            );
          }
        })
        .catch(() => {
          if (active) {
            setLayers({});
            setLayersFailed(true);
          }
        })
        .finally(() => {
          if (active) setLayersLoading(false);
        });
    }, 300);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [selected, gatePreset, recoverTick]);

  // 参考报告只拉缺失的：新加入（含从资料库跨页加入、刷新后从 localStorage 恢复）逐家补，
  // 已有结果（含重算后写回的）不覆盖，避免闪回 loading 态。
  const reportRun = useRef(0);
  useEffect(() => {
    // 每跑一轮换一个编号：上一轮还在路上的响应（含失败）作废，不会把新一轮的结果改回失败
    const run = ++reportRun.current;
    for (const name of selected) {
      if (reports[name] !== undefined) continue;
      getReliability(name)
        .then(({ report }) => {
          if (reportRun.current !== run) return;
          setReports((prev) =>
            prev[name] === undefined ? { ...prev, [name]: report } : prev,
          );
          setReportFailures((prev) =>
            prev.includes(name) ? prev.filter((item) => item !== name) : prev,
          );
        })
        .catch(() => {
          if (reportRun.current !== run) return;
          setReports((prev) =>
            prev[name] === undefined ? { ...prev, [name]: null } : prev,
          );
          setReportFailures((prev) =>
            prev.includes(name) ? prev : [...prev, name],
          );
        });
    }
    // reports 不进依赖：它只是「哪些已拉过」的记账，入依赖会在每次写回后重跑整段。
    // recoverTick 必须在：重试 / 后端恢复后这一段要重跑，清掉的 null 才会被重新去取。
  }, [selected, recoverTick]); // eslint-disable-line react-hooks/exhaustive-deps
  useBackendReload(retryReads);

  const rows = useMemo(
    () => selected.map((name) => ({ company: name, report: reports[name] })),
    [selected, reports],
  );
  // 还有公司的报告在途：报告类图表的空窗期先说明数据在路上，别下「没有维度分」的结论
  const reportsLoading = selected.some((name) => reports[name] === undefined);
  // 有读取没成功：图表空着时说的是「没读到」，不是「没有数据」
  const reportsFailed = reportFailures.some((name) => selected.includes(name));
  const readFailed = reportsFailed || layersFailed;
  // 「一键补数据」的目标：报告已读且没有综合分的公司（从未算过与「依据不足」都算缺数据）。
  // 读失败的公司不算——它可能早就有报告，补采是白跑一轮多平台检索。
  const needsCollect = useMemo(
    () =>
      selected.filter((name) => {
        if (reportFailures.includes(name)) return false;
        const report = reports[name];
        return (
          report !== undefined && (report === null || report.score == null)
        );
      }),
    [selected, reports, reportFailures],
  );

  // 加入对比的唯一入口：下拉点选或回车选高亮项。刻意不做「按原文加入」——
  // 横评的数据面是已保存岗位与报告，未登记的公司加了也是空行；等检索请求返回再选。
  function pick(name: string) {
    const trimmed = name.trim();
    if (!trimmed) return;
    const result = addCompareCompany(trimmed);
    if (result === "exists") {
      toast("这家公司已在对比列表里。");
      return;
    }
    if (result === "full") {
      toast(`一次最多横评 ${MAX_COMPANIES} 家，先移除几家再加入。`);
      return;
    }
    setQuery("");
    setSearchOpen(false);
  }
  function submitSearch(event: FormEvent) {
    event.preventDefault();
    if (suggestions[highlight]) pick(suggestions[highlight].company);
  }
  function onSearchKeyDown(event: React.KeyboardEvent) {
    if (event.key === "ArrowDown" && suggestions.length) {
      event.preventDefault();
      setHighlight((index) => (index + 1) % suggestions.length);
    } else if (event.key === "ArrowUp" && suggestions.length) {
      event.preventDefault();
      setHighlight(
        (index) => (index - 1 + suggestions.length) % suggestions.length,
      );
    } else if (event.key === "Enter") {
      // 显式处理回车：不依赖浏览器对表单的默认提交行为（合成事件/某些输入法下不会触发）。
      event.preventDefault();
      if (suggestions[highlight]) pick(suggestions[highlight].company);
    } else if (event.key === "Escape") setSearchOpen(false);
  }
  function removeCompany(name: string) {
    removeCompareCompany(name);
  }
  async function recomputeAll() {
    if (!selected.length || computing || batchProgress) return;
    setComputing(true);
    const done: string[] = [];
    const failed: string[] = [];
    for (const [index, name] of selected.entries()) {
      setProgress(`重算中 ${index + 1}/${selected.length}`);
      try {
        const report = await computeReliability(name);
        setReports((prev) => ({ ...prev, [name]: report }));
        done.push(name);
      } catch (err) {
        failed.push(`${name}：${(err as Error).message}`);
      }
    }
    setComputing(false);
    setProgress("");
    toast(
      failed.length
        ? `重算完成 ${done.length} 家，失败 ${failed.length} 家：${failed.join("；")}`
        : `已重新计算 ${done.length} 家，图表已更新。`,
    );
    getCompareCompanies(query.trim())
      .then((data) => setSuggestions(data.companies))
      .catch(() => {});
  }

  // 单公司补数据：发起多平台检索（公告+快查+岗位渠道串行跑，每渠道独立成败），全部结束后
  // 自动重算该公司并刷新分层——把「缺数据 → 补采 → 出分」闭环留在横评页里。一次只跑一家。
  async function collectCompanyData(
    company: string,
    sourceIds = [...signalSelection.selected],
  ) {
    if (
      collecting ||
      computing ||
      signalSelection.loading ||
      signalSelection.error
    )
      return;
    // 发起即取消付费勾选（防后续误触逐家计费）；非付费勾选保留并随 setSelected 写入记忆。
    signalSelection.setSelected(
      signalSelection.selected.filter(
        (id) => signalSelection.sources?.[id].tier !== "paid",
      ),
    );
    setCollecting(company);
    const progressToast = toast(
      `正在为「${company}」补充岗位、完整 JD 与所选信号来源，约需几分钟…`,
      "notice",
      true,
    );
    try {
      const started = await startCompanyResearch(company, 30, sourceIds);
      setCollectionResults((previous) => ({
        ...previous,
        [company]: started.tasks,
      }));
      const results = await Promise.all(
        started.tasks.map(async (initial) => {
          try {
            // 排队等浏览器的轮次不计入 900 轮上限（taskPollBudget）：位次与取消入口在顶栏
            // 「浏览器队列」芯片里。
            const budget = taskPollBudget(900);
            let latest: Task | null = null;
            while (budget.tick(latest)) {
              await new Promise((resolve) =>
                setTimeout(resolve, budget.delay(latest, 2000)),
              );
              const { task } = await getTask(initial.id);
              latest = task;
              setCollectionResults((previous) => ({
                ...previous,
                [company]: (previous[company] || []).map((item) =>
                  item.id === task.id ? task : item,
                ),
              }));
              if (task.status !== "running" && task.status !== "pending")
                return task;
            }
            return {
              ...initial,
              status: "failed",
              message: "等待超时，请在采集记录查看后台最终结果。",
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
      setCollectionResults((previous) => ({ ...previous, [company]: results }));
      // identity_pending 是宁缺毋滥的待确认闸门（2026-12-04）：同名多主体没确认主体前不落信号。
      // 不算进「未完整完成」的红 toast——它有自己的确认入口，收尾话术如实分开说。
      // skipped 是按规则主动不执行（未配置模型等），同样不算——口径见 SignalSources.isTaskIncomplete。
      const failed = results.filter((task) => isTaskIncomplete(task.status));
      // 后台收尾已重算；读取它生成的报告，避免再次采集或吞掉重算失败。
      const data = await getReliability(company);
      setReports((previous) => ({ ...previous, [company]: data.report }));
      const layerData = await getCompanyLayers(selectedRef.current, {
        own_min: gateRef.current.own,
        city_min: gateRef.current.city,
      });
      setLayers(
        Object.fromEntries(
          layerData.companies.map((row) => [row.company, row]),
        ),
      );
      toast(
        failed.length
          ? `「${company}」有 ${failed.length} 个渠道未完整完成（${failed.map((task) => CHANNEL_NAMES[task.source] || task.source).join("、")}），请展开执行结果查看原因。`
          : `「${company}」补充完成，已重算并刷新图表。`,
        failed.length ? "error" : "notice",
      );
    } catch (err) {
      toast(`补充或读取结果未完成：${(err as Error).message}`, "error");
    } finally {
      dismissToast(progressToast);
      setCollecting(null);
    }
  }

  // 一键补数据：对未出分的公司逐家串行补采（复用 collectCompanyData 的「采集→重算→刷新」闭环，
  // 一次只跑一家，避免多个浏览器实例抢资源）。批次列表在启动时定格——中途某家补完出了分也不影响队列。
  async function collectMissing() {
    if (!needsCollect.length || collecting || batchProgress || computing)
      return;
    const queue = needsCollect.slice();
    const sourceIds = [...signalSelection.selected];
    for (const [index, name] of queue.entries()) {
      setBatchProgress({ index: index + 1, total: queue.length });
      await collectCompanyData(name, sourceIds);
    }
    setBatchProgress(null);
    getCompareCompanies(query.trim())
      .then((data) => setSuggestions(data.companies))
      .catch(() => {});
  }
  const batchTitle = reportsLoading
    ? "参考报告还在读取，稍候即可一键补采"
    : readFailed
      ? "有公司的参考报告或岗位分层没能读出来——先点上方「重试」读回来，再决定要不要补采；读失败的公司不在本次补采范围里。"
      : !needsCollect.length
        ? "所选公司都已有综合参考分，无需补采"
        : `对未出分的公司逐家发起多平台检索（公告+快查+岗位多渠道），收尾自动把该公司 BOSS/智联的列表岗位补读成完整 JD，完成后自动重算并刷新图表。本次补充：${needsCollect.join("、")}`;

  // ── 图表 option 全部由 rows/layers 推导；没有可用数据时面板退成一句提示，不画空坐标系。 ──
  const radarOption = useMemo<ChartOption | null>(() => {
    const usable = rows.filter((row) =>
      row.report?.dimensions.some((item) => item.score != null),
    );
    if (!usable.length) return null;
    return {
      color: PALETTE,
      tooltip: {},
      legend: { bottom: 0, type: "scroll", textStyle: { fontSize: 11 } },
      radar: {
        indicator: DIMENSIONS.map(([, label]) => ({ name: label, max: 100 })),
        radius: "58%",
        center: ["50%", "44%"],
        splitNumber: 4,
        axisName: { color: "#6b7280", fontSize: 11 },
      },
      series: [
        {
          type: "radar",
          symbolSize: 3,
          data: usable.map((row) => ({
            name: shortName(row.company),
            value: DIMENSIONS.map(([key]) => dimScore(row.report, key) ?? 0),
            lineStyle: { width: 2 },
            areaStyle: { opacity: 0.07 },
          })),
        },
      ],
    };
  }, [rows]);

  const overallOption = useMemo<ChartOption | null>(() => {
    const scored = rows
      .filter((row) => row.report?.score != null)
      .sort((a, b) => (b.report?.score ?? 0) - (a.report?.score ?? 0));
    if (!scored.length) return null;
    return {
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: { top: 0, textStyle: { fontSize: 11 } },
      grid: { left: 8, right: 40, top: 30, bottom: 8, containLabel: true },
      xAxis: { type: "value", max: 100, axisLabel: { fontSize: 11 } },
      yAxis: {
        type: "category",
        inverse: true,
        data: scored.map((row) => shortName(row.company)),
        axisLabel: { fontSize: 11 },
      },
      series: [
        {
          name: "综合参考分",
          type: "bar",
          barWidth: 14,
          data: scored.map((row) => row.report!.score as number),
          itemStyle: { color: (param: { value: number }) => tone(param.value) },
          label: { show: true, position: "right", fontSize: 11 },
        },
        {
          name: "维度覆盖 %（按权重）",
          type: "bar",
          barWidth: 14,
          data: scored.map((row) =>
            Math.round((row.report?.confidence ?? 0) * 100),
          ),
          itemStyle: { color: "#c7d2d8" },
          label: {
            show: true,
            position: "right",
            fontSize: 11,
            color: "#64748b",
          },
        },
      ],
    };
  }, [rows]);

  // 岗位构成：公司级薪资中位数不可比的根源在职类构成不同——先把构成摆出来。
  const mixOption = useMemo<ChartOption | null>(() => {
    const entries = selected.map((name) => ({
      company: name,
      data: layers[name],
    }));
    if (!entries.some((entry) => (entry.data?.total_jobs ?? 0) > 0))
      return null;
    const roles: string[] = [];
    for (const entry of entries)
      for (const item of entry.data?.mix ?? [])
        if (!roles.includes(item.role)) roles.push(item.role);
    return {
      color: PALETTE,
      tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
      legend: { top: 0, textStyle: { fontSize: 11 }, type: "scroll" },
      grid: { left: 8, right: 16, top: 30, bottom: 8, containLabel: true },
      xAxis: {
        type: "category",
        data: entries.map((entry) => shortName(entry.company)),
        axisLabel: {
          fontSize: 11,
          interval: 0,
          rotate: entries.length > 4 ? 15 : 0,
        },
      },
      yAxis: {
        type: "value",
        name: "已存岗位",
        nameTextStyle: { fontSize: 11 },
        axisLabel: { fontSize: 11 },
      },
      series: roles.map((role) => ({
        name: role,
        type: "bar",
        stack: "jobs",
        barWidth: 26,
        data: entries.map(
          (entry) =>
            entry.data?.mix.find((item) => item.role === role)?.jobs ?? 0,
        ),
      })),
    };
  }, [selected, layers]);

  // 同层薪资：选定 职类×经验×学历，比各公司该层报价中位数与同城同层对照；口径与报告同源同闸门。
  const layerOptions = useMemo(() => {
    const merged: Record<
      string,
      { key: string; label: string; total: number }
    > = {};
    for (const row of Object.values(layers)) {
      for (const item of row.layers) {
        const key = layerKeyOf(item);
        const entry =
          merged[key] ??
          (merged[key] = { key, label: layerLabel(item), total: 0 });
        entry.total += item.company_jobs;
      }
    }
    return Object.values(merged).sort((a, b) => b.total - a.total);
  }, [layers]);
  const activeLayer =
    layerOptions.find((item) => item.key === layerKey) ?? layerOptions[0];
  const layerPayRows = useMemo(() => {
    if (!activeLayer) return [];
    return selected.map((name) => {
      const row = layers[name];
      return {
        company: name,
        city: row?.city ?? "",
        layer: row?.layers.find((item) => layerKeyOf(item) === activeLayer.key),
      };
    });
  }, [selected, layers, activeLayer]);
  const layerPayOption = useMemo<ChartOption | null>(() => {
    const passing = layerPayRows.filter(
      (row) => row.layer?.gate === "pass" && row.layer?.company_median,
    );
    if (!passing.length) return null;
    return {
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (params: unknown) => {
          const list = Array.isArray(params)
            ? (params as { dataIndex: number }[])
            : [params as { dataIndex: number }];
          const index = list[0]?.dataIndex ?? 0;
          const row = passing[index];
          if (!row?.layer) return "";
          const d = row.layer;
          return [
            `<b>${row.company}</b>（${row.city}）`,
            `本公司该层 ${fmt(d.company_median!)} 元（${d.company_jobs} 条）`,
            `同城同层 ${fmt(d.city_median!)} 元（${d.city_jobs} 条）`,
            `比值 ${d.ratio}`,
            "报价对比 ≠ 实际到手薪资",
          ].join("<br/>");
        },
      },
      legend: { top: 0, textStyle: { fontSize: 11 } },
      grid: { left: 8, right: 16, top: 30, bottom: 8, containLabel: true },
      xAxis: {
        type: "category",
        data: passing.map((row) => shortName(row.company)),
        axisLabel: {
          fontSize: 11,
          interval: 0,
          rotate: passing.length > 3 ? 18 : 0,
        },
      },
      yAxis: {
        type: "value",
        name: "元/月",
        nameTextStyle: { fontSize: 11 },
        axisLabel: { fontSize: 11 },
      },
      series: [
        {
          name: "本公司该层中位数",
          type: "bar",
          barWidth: 16,
          data: passing.map((row) => row.layer!.company_median!),
          itemStyle: { color: "#2f6f6f" },
        },
        {
          name: "同城同层中位数",
          type: "bar",
          barWidth: 16,
          data: passing.map((row) => row.layer!.city_median!),
          itemStyle: { color: "#c9b98a" },
        },
      ],
    };
  }, [layerPayRows]);
  const layerGapNote = useMemo(() => {
    const parts = layerPayRows
      .filter((row) => row.layer?.gate !== "pass")
      .map((row) => {
        if (!row.layer) return `${row.company}（无此层岗位）`;
        if (row.layer.gate === "few_company")
          return `${row.company}（本公司 ${row.layer.company_jobs} 条，需 ≥${GATE_PRESETS[gatePreset].own} 条）`;
        return `${row.company}（同城同层 ${row.layer.city_jobs} 条，需 ≥${GATE_PRESETS[gatePreset].city} 条）`;
      });
    return parts.join(" · ");
  }, [layerPayRows, gatePreset]);

  const jdRows = useMemo(
    () =>
      rows
        .map((row) => ({
          company: row.company,
          data: findingData(row.report, "jd_specificity"),
        }))
        .filter((row) => row.data && (row.data.jobs ?? 0) > 0),
    [rows],
  );
  const jdOption = useMemo<ChartOption | null>(() => {
    if (!jdRows.length) return null;
    return {
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        formatter: (params: unknown) => {
          const list = Array.isArray(params)
            ? (params as { dataIndex: number }[])
            : [params as { dataIndex: number }];
          const index = list[0]?.dataIndex ?? 0;
          const row = jdRows[index];
          if (!row?.data) return "";
          const d = row.data;
          return [
            `<b>${row.company}</b>`,
            `${d.jobs} 条完整岗位描述`,
            `平均 ${fmt(d.chars_mean)} 字 · 职责条目 ${num(d.items_mean)} 条`,
            `可识别技术栈 ${num(d.skills_mean)} 项 · 量化结果条目占比 ${Math.round((d.quantified_share ?? 0) * 100)}%`,
            "衡量描述具体度，不代表技术实力",
          ].join("<br/>");
        },
      },
      grid: { left: 8, right: 30, top: 24, bottom: 8, containLabel: true },
      xAxis: {
        type: "category",
        data: jdRows.map((row) => shortName(row.company)),
        axisLabel: {
          fontSize: 11,
          interval: 0,
          rotate: jdRows.length > 3 ? 18 : 0,
        },
      },
      yAxis: {
        type: "value",
        name: "平均字数",
        nameTextStyle: { fontSize: 11 },
        axisLabel: { fontSize: 11 },
      },
      series: [
        {
          type: "bar",
          barWidth: 20,
          data: jdRows.map((row) => row.data!.chars_mean),
          itemStyle: { color: "#4a7ba6" },
          label: { show: true, position: "top", fontSize: 11 },
        },
      ],
    };
  }, [jdRows]);

  return (
    <div className="compare-page">
      <section className="paper-panel compare-controls">
        <div className="section-heading">
          <div>
            <h2>选择对比公司</h2>
          </div>
          <div className="compare-toolbar-actions">
            <button
              type="button"
              className="button secondary"
              disabled={
                !needsCollect.length ||
                !selected.length ||
                computing ||
                Boolean(collecting) ||
                Boolean(batchProgress) ||
                signalSelection.loading ||
                Boolean(signalSelection.error)
              }
              title={batchTitle}
              onClick={() => void collectMissing()}
            >
              {batchProgress ? <span className="spinner" /> : null}
              {batchProgress
                ? `补充中 ${batchProgress.index}/${batchProgress.total}`
                : `一键补数据${needsCollect.length ? `（${needsCollect.length} 家）` : ""}`}
            </button>
            <button
              type="button"
              className="button primary"
              disabled={
                !selected.length ||
                computing ||
                Boolean(collecting) ||
                Boolean(batchProgress)
              }
              title="只重算各家已保存的材料（本地统计+已采集证据），不联网采集；材料不够的公司不会出分，需要先用「一键补数据」补采"
              onClick={() => void recomputeAll()}
            >
              {computing ? <span className="spinner" /> : null}
              {computing && progress ? progress : "重新计算所选"}
            </button>
          </div>
        </div>
        <details className="signal-collection compare-signal-sources">
          <summary>
            补数据来源 · 已选 {signalSelection.selected.length} 个信号来源
            {signalSelection.sources &&
            signalSelection.selected.some(
              (id) => signalSelection.sources![id].tier === "paid",
            )
              ? " · 含付费 API"
              : ""}
          </summary>
          <p className="tiny-label">
            补数据会先检索岗位、公告与公开网页，再执行下列所选来源并重算。批量操作会对每家公司分别调用；勾选付费
            API 可能逐家计费。待实测来源初始不选，勾选会记住（付费 API
            除外，每次手动勾选）。
          </p>
          {signalSelection.loading ? (
            <p className="tiny-label" role="status">
              正在读取来源设置…
            </p>
          ) : signalSelection.error ? (
            <p className="tiny-label" role="status">
              读取失败：{signalSelection.error}
            </p>
          ) : signalSelection.sources ? (
            <SignalSourceChoices
              sources={signalSelection.sources}
              selected={signalSelection.selected}
              onChange={signalSelection.setSelected}
              disabled={
                computing || Boolean(collecting) || Boolean(batchProgress)
              }
            />
          ) : null}
          <button
            className="text-button"
            type="button"
            disabled={
              computing ||
              Boolean(collecting) ||
              Boolean(batchProgress) ||
              signalSelection.loading
            }
            onClick={() => void signalSelection.load()}
          >
            刷新来源设置（保留已记住的勾选）
          </button>
        </details>
        {Object.keys(collectionResults).length ? (
          <details className="signal-collection compare-collection-results">
            <summary>本轮逐渠道执行结果</summary>
            {Object.entries(collectionResults).map(([company, tasks]) => (
              <div key={company}>
                <h3>{company}</h3>
                <SignalTaskResults tasks={tasks} />
              </div>
            ))}
          </details>
        ) : null}
        <form className="compare-add-row" onSubmit={submitSearch}>
          <div className="compare-search" ref={searchBox}>
            <input
              value={query}
              onChange={(event) => {
                setQuery(event.target.value);
                setSearchOpen(true);
              }}
              onFocus={() => setSearchOpen(true)}
              onKeyDown={onSearchKeyDown}
              placeholder="检索公司名，点选结果加入对比"
              maxLength={300}
              aria-label="检索公司名称"
              aria-autocomplete="list"
              role="combobox"
              aria-expanded={searchOpen}
            />
            {searchOpen && suggestions.length > 0 ? (
              <div className="compare-search-panel" role="listbox">
                {suggestions.map((item, index) => {
                  const chosen = selected.includes(item.company);
                  return (
                    <button
                      type="button"
                      role="option"
                      aria-selected={index === highlight}
                      key={item.company}
                      className={`compare-search-item${index === highlight ? " active" : ""}`}
                      disabled={chosen}
                      onMouseEnter={() => setHighlight(index)}
                      onClick={() => pick(item.company)}
                    >
                      <span className="compare-search-name">
                        {item.company}
                      </span>
                      <span className="compare-search-meta">
                        {item.jobs_count > 0 ? (
                          <>{item.jobs_count} 条岗位</>
                        ) : (
                          <span className="muted">无岗位</span>
                        )}
                        {item.score != null ? (
                          <span className="compare-search-score">
                            {" "}
                            · 参考分 {num(item.score)} · 覆盖{" "}
                            {Math.round((item.confidence ?? 0) * 100)}%
                          </span>
                        ) : (
                          <span className="muted"> · 未出分</span>
                        )}
                        {chosen ? (
                          <span className="compare-search-chosen">已加入</span>
                        ) : null}
                      </span>
                    </button>
                  );
                })}
              </div>
            ) : null}
            {searchOpen &&
            searching &&
            query.trim() &&
            suggestions.length === 0 ? (
              <div className="compare-search-panel compare-search-none">
                搜索中…
              </div>
            ) : null}
            {searchOpen &&
            !searching &&
            query.trim() &&
            suggestions.length === 0 ? (
              <div className="compare-search-panel compare-search-none">
                没有匹配「{query.trim()}
                」的已登记公司。先在岗位研究里采集该公司的岗位，或等资料库登记后再来。
              </div>
            ) : null}
          </div>
          <button
            className="button secondary"
            type="submit"
            disabled={!suggestions[highlight]}
            title="把检索框当前高亮的公司加入对比列表（也可直接点检索结果）"
          >
            加入所选
          </button>
        </form>
        {selected.length ? (
          <div className="compare-chips">
            {selected.map((name) => (
              <span key={name} className="compare-chip">
                <span
                  className="compare-chip-status"
                  data-state={
                    reports[name] === undefined
                      ? "loading"
                      : reports[name]
                        ? "ready"
                        : "missing"
                  }
                />
                {name}
                <button
                  type="button"
                  className="compare-chip-collect"
                  disabled={
                    computing ||
                    Boolean(collecting) ||
                    Boolean(batchProgress) ||
                    signalSelection.loading ||
                    Boolean(signalSelection.error)
                  }
                  title={
                    collecting && collecting !== name
                      ? `正在补充「${collecting}」，完成后可继续`
                      : "单独补采这一家：多平台检索岗位与公告并补读完整 JD（约几分钟），完成后自动重算"
                  }
                  aria-label={`补充 ${name} 的岗位与资料`}
                  onClick={() => void collectCompanyData(name)}
                >
                  {collecting === name ? (
                    <span className="spinner" aria-hidden="true" />
                  ) : (
                    "↻"
                  )}
                </button>
                <button
                  type="button"
                  aria-label={`移除 ${name}`}
                  title={`从对比列表移除「${name}」`}
                  onClick={() => removeCompany(name)}
                >
                  ×
                </button>
              </span>
            ))}
          </div>
        ) : null}
      </section>

      {selected.length === 0 ? (
        // 空态一份说明（批次 3 D11 E2）：加入方式讲一遍；此前面板内与面板下各说一遍。
        <section className="paper-panel compare-empty">
          <p className="body-small muted">
            在上方输入公司名加入对比（最多 {MAX_COMPANIES}{" "}
            家），或在公司资料库、岗位详情里点「加入对比」；加入后点「重新计算所选」会先自动刷新各家的本地统计——存过岗位就能出分，未出分的用「一键补数据」批量补采。
          </p>
        </section>
      ) : (
        <>
          {/* 读失败（批次 3）：先说「没读到」并给重试，不让下面三张空图去下「没有数据」的结论 */}
          {readFailed && (
            <LoadError
              compact
              message="有公司的参考报告或岗位分层没能读出来，读回来之前先别按「没有数据」处理。"
              onRetry={retryReads}
            />
          )}
          <div className="compare-grid">
            <section className="paper-panel compare-chart-panel">
              <div className="compare-chart-title">
                <h3>六维参考对比</h3>
                <span className="tiny-label">
                  雷达 · 0 值表示该维度暂无依据，不代表负面信号
                </span>
              </div>
              {radarOption ? (
                <EChart className="compare-chart" option={radarOption} />
              ) : (
                <p className="compare-chart-empty">
                  {reportsLoading
                    ? "正在读取参考报告…"
                    : reportsFailed
                      ? "参考报告还没读全，先点上方「重试」。"
                      : "所选公司都还没有可绘制的维度分——材料不够时先用「一键补数据」补采，再重算。"}
                </p>
              )}
            </section>
            <section className="paper-panel compare-chart-panel">
              <div className="compare-chart-title">
                <h3>综合参考分与维度覆盖</h3>
                <span className="tiny-label">
                  排列只是阅读顺序；覆盖低的公司分数波动大
                </span>
              </div>
              {overallOption ? (
                <EChart className="compare-chart" option={overallOption} />
              ) : (
                <p className="compare-chart-empty">
                  {reportsLoading
                    ? "正在读取参考报告…"
                    : reportsFailed
                      ? "参考报告还没读全，先点上方「重试」。"
                      : "还没有公司出综合分——材料不够时先用「一键补数据」补采，再重算。"}
                </p>
              )}
            </section>
            <section className="paper-panel compare-chart-panel">
              <div className="compare-chart-title">
                <h3>岗位构成</h3>
                <span className="tiny-label">
                  职类分布不同，公司级薪资中位数不可直接比
                </span>
              </div>
              {mixOption ? (
                <EChart className="compare-chart" option={mixOption} />
              ) : (
                <p className="compare-chart-empty">
                  {layersLoading
                    ? "正在读取岗位构成…"
                    : "所选公司还没有已保存岗位。"}
                </p>
              )}
            </section>
            <section className="paper-panel compare-chart-panel">
              <div className="compare-chart-title">
                <h3>同层薪资对比</h3>
                <select
                  className="compare-layer-select"
                  value={gatePreset}
                  aria-label="对比口径（样本量门槛）"
                  title="控制哪些分层能进入本页图表（样本量门槛）：本地样本薄时换「宽松」看得到中位数；报告的出分门槛固定，不受此选择影响"
                  onChange={(event) =>
                    changeGatePreset(event.target.value as GatePreset)
                  }
                >
                  {(Object.keys(GATE_PRESETS) as GatePreset[]).map((key) => (
                    <option key={key} value={key}>
                      {GATE_PRESETS[key].label}
                    </option>
                  ))}
                </select>
                {layerOptions.length ? (
                  <select
                    className="compare-layer-select"
                    value={activeLayer?.key ?? ""}
                    aria-label="选择对比层级"
                    title="选择要对比的岗位分层（职类·经验·学历）；各公司只与各自城市的同层岗位对照"
                    onChange={(event) => setLayerKey(event.target.value)}
                  >
                    {layerOptions.map((item) => (
                      <option key={item.key} value={item.key}>
                        {item.label}（合计 {item.total} 条）
                      </option>
                    ))}
                  </select>
                ) : null}
              </div>
              <span className="tiny-label">
                同职类·同经验·同学历的报价中位数；各公司只与各自城市的同层对照；门槛只影响本页入图，报告口径固定
              </span>
              {layerPayOption ? (
                <EChart className="compare-chart" option={layerPayOption} />
              ) : (
                <p className="compare-chart-empty">
                  {layersLoading
                    ? "正在读取岗位构成…"
                    : layerOptions.length
                      ? `所选层级没有公司过闸（当前口径：本公司 ≥${GATE_PRESETS[gatePreset].own} 条、同城同层 ≥${GATE_PRESETS[gatePreset].city} 条），可切更宽的对比口径。`
                      : "所选公司还分不出可比层（岗位缺职类或经验/学历标注）。"}
                </p>
              )}
              {layerGapNote ? (
                <p className="tiny-label compare-layer-note">
                  未入图：{layerGapNote}
                </p>
              ) : null}
            </section>
            <section className="paper-panel compare-chart-panel">
              <div className="compare-chart-title">
                <h3>岗位描述具体度</h3>
                <span className="tiny-label">
                  只统计完整 JD；衡量讲得多具体，不是技术实力
                </span>
              </div>
              {jdOption ? (
                <EChart className="compare-chart" option={jdOption} />
              ) : (
                <p className="compare-chart-empty">
                  {reportsLoading
                    ? "正在读取参考报告…"
                    : layersFailed
                      ? "岗位分层还没读出来，先点上方「重试」。"
                      : "还没有公司有完整岗位描述（列表摘要不参与评估）。"}
                </p>
              )}
            </section>
          </div>

          <section className="paper-panel compare-table-panel">
            <div className="section-heading">
              <div>
                <h2>明细对照</h2>
              </div>
            </div>
            <div className="compare-table-wrap">
              <table className="compare-table">
                <thead>
                  <tr>
                    <th>公司</th>
                    <th>综合分</th>
                    <th>覆盖</th>
                    {DIMENSIONS.map(([, label]) => (
                      <th key={label}>{label}</th>
                    ))}
                    <th>岗位样本</th>
                    <th>完整JD</th>
                    <th>薪资比值（报告口径）</th>
                    <th>计算于</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((row) => {
                    const report = row.report;
                    const pay = findingData(report, "pay_vs_city_median");
                    const coverage = findingData(
                      report,
                      "salary_quote_coverage",
                    );
                    const jd = findingData(report, "jd_specificity");
                    const layersRow = layers[row.company];
                    return (
                      <tr key={row.company}>
                        <td className="compare-table-company">{row.company}</td>
                        <td>
                          {report == null ? (
                            report === undefined ? (
                              "读取中"
                            ) : (
                              "暂不出分"
                            )
                          ) : report.score == null ? (
                            <span className="muted">暂不出分</span>
                          ) : (
                            <b style={{ color: tone(report.score) }}>
                              {num(report.score)}
                            </b>
                          )}
                        </td>
                        <td>
                          {report
                            ? `${Math.round(report.confidence * 100)}%`
                            : "—"}
                        </td>
                        {DIMENSIONS.map(([key]) => (
                          <td key={key}>
                            {dimScore(report, key) == null ? (
                              <span className="muted">—</span>
                            ) : (
                              num(dimScore(report, key) as number)
                            )}
                          </td>
                        ))}
                        <td>
                          {layersRow
                            ? `${layersRow.parseable}/${layersRow.total_jobs}`
                            : coverage
                              ? `${coverage.known ?? 0}/${coverage.total ?? 0}`
                              : "—"}
                        </td>
                        <td>{jd ? (jd.jobs ?? 0) : "—"}</td>
                        <td>
                          {pay && (pay.ratio ?? 0) > 0
                            ? `比值 ${pay.ratio}`
                            : "—"}
                        </td>
                        <td>{report ? date(report.computed_at) : "未生成"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <section className="paper-panel compare-disclaimer">
            <p className="tiny-label">
              对比图只呈现各公司本地已保存材料算出的主观参考值：维度覆盖低、样本量小的公司分数波动大（悬停图表可见样本数），图中
              0
              值维度表示「暂无依据」而不是负面信号。薪资对比按职类·经验·学历分层——不同职类构成的公司之间，公司级中位数不可直接比。这是阅读辅助，不是公司排名，也不构成对任何公司的评价或结论。
            </p>
          </section>
        </>
      )}
    </div>
  );
}
