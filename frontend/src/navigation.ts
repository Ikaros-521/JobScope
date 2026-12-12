// 视图与导航的共享定义（2026-11-19 自 App.tsx 拆出）：App 壳做路由与侧栏，
// JobResearch 等工作区组件需要引用同一套视图集合与深链解析，放独立模块避免循环导入。

export type ViewId =
  | "today"
  | "jobs"
  | "favorites"
  | "resume"
  | "profile"
  | "workshop"
  | "runway"
  | "jd-assessment"
  | "failure-museum"
  | "prep-plan"
  | "sources"
  | "evidence"
  | "compare"
  | "interview"
  | "global"
  | "knowledge"
  | "logs"
  | "settings";
export type SettingsTab = "model" | "system" | "extensions";

export type NavItem = { id: ViewId; icon: string; label: string };

// 导航分两层（2026-12-12 易用性方案批次 7，杠杆 G）：常用入口常驻，其余视图收进
// 「全部工作区」、默认收起。此前五组 18 项里四组默认展开——首屏侧栏摆着 15 项加 4 个折叠钮，
// 而生产数据显示低频视图（测评卷、面经、知识库…）一个月用不了几次，高频入口被淹在里面。
// 18 个视图一个不删：变的只是入口的位置，深链、⌘K「前往」、各页跳转都不受影响；
// 用户手动展开「全部工作区」后会记住（见 App）。
// 2026-12-06 批次 3 定下的「按此刻要做什么」分组保留为「全部工作区」里的分段标题。
export const QUICK_NAV: NavItem[] = [
  { id: "global", icon: "chat", label: "全局对话" },
  { id: "today", icon: "sun", label: "今日概览" },
  { id: "jobs", icon: "jobs", label: "岗位研究" },
  { id: "favorites", icon: "star", label: "收藏" },
  { id: "evidence", icon: "book", label: "公司资料库" },
];
export const WORKSPACE_SECTIONS: {
  id: string;
  label: string;
  items: NavItem[];
}[] = [
  {
    id: "opportunity",
    label: "找机会",
    items: [{ id: "compare", icon: "chart", label: "公司对比" }],
  },
  {
    id: "prep",
    label: "备战面试",
    items: [
      { id: "interview", icon: "mic", label: "模拟面试" },
      { id: "prep-plan", icon: "target", label: "备战计划" },
      { id: "jd-assessment", icon: "filter", label: "反向JD测评" },
      { id: "failure-museum", icon: "museum", label: "失败博物馆" },
    ],
  },
  {
    id: "materials",
    label: "我的材料",
    items: [
      { id: "resume", icon: "resume", label: "我的简历" },
      { id: "workshop", icon: "wand", label: "简历工坊" },
      { id: "profile", icon: "book", label: "个人资料库" },
      { id: "runway", icon: "wallet", label: "生存跑道" },
      { id: "knowledge", icon: "knowledge", label: "知识库" },
    ],
  },
  {
    id: "system",
    label: "系统",
    items: [
      { id: "sources", icon: "source", label: "数据与采集" },
      { id: "logs", icon: "menu", label: "运行日志" },
      { id: "settings", icon: "settings", label: "设置中心" },
    ],
  },
];
// 侧栏的可折叠分组。现在只有一个（「全部工作区」）；保留数组形态，App 的渲染与
// 「当前视图在不在分组里」的判断不用特判，将来要再分组也不用改调用方。
export const NAV_GROUPS: {
  id: string;
  label: string;
  items: NavItem[];
}[] = [
  {
    id: "all",
    label: "全部工作区",
    items: WORKSPACE_SECTIONS.flatMap((section) => section.items),
  },
];
export const NAV_ITEMS: readonly NavItem[] = [
  ...QUICK_NAV,
  ...NAV_GROUPS.flatMap((group) => group.items),
];

// 「全部工作区」是否由用户手动展开的存储键（"1" / "0"）。换新键而不沿用 v2：v2 存的是
// 「展开的组 id 列表」，与这里的单个布尔不是一个语义，旧值里也没有 "all"，没有迁移价值。
// 只有手动展开 / 收起才写这个键，因跳转而临时展开的不写。
export const NAV_STORAGE_KEY = "jobscope-nav-workspace-open";

// 视图级深链（P1，2026-11-19）：#/<view> 双向同步——刷新/书签保位，浏览器回退走回上个视图。
// 用 #/ 前缀避开与页面内元素 id 的锚点冲突；不认识的 hash 落回今日概览。
export const VIEW_IDS: readonly ViewId[] = NAV_ITEMS.map((item) => item.id);
export function viewFromHash(): ViewId | null {
  const hash = window.location.hash;
  if (!hash.startsWith("#/")) return null;
  const candidate = hash.slice(2).split("?")[0];
  return (VIEW_IDS as readonly string[]).includes(candidate)
    ? (candidate as ViewId)
    : null;
}
// 视图级深链可带查询参数（如 #/interview?job=<id> 预选岗位开模拟面试）；仅同视图刷新/回退时有意义。
export function hashQuery(): URLSearchParams {
  const hash = window.location.hash;
  const query = hash.includes("?") ? hash.slice(hash.indexOf("?") + 1) : "";
  return new URLSearchParams(query);
}
