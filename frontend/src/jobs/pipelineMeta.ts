// 机会管线（2026-11-17）的共享元数据：状态字典唯一事实源（2026-12-09 B4 抽出）。
// 此前 FavoritesView / JobCard / TodayView 各持一份本地复制（三处漂移风险），
// JobResearch 又值导入了 FavoritesView 把整个 42KB 视图拖进首包——统一到这个
// 零依赖常量模块后，首包只含这几十行。
// 顺序即推进方向；与收藏共用一个篮子：给未收藏岗位设状态会自动收藏，
// 取消收藏即移出管线（后端语义）。
export const PIPELINE_ORDER = [
  "interested",
  "applied",
  "interviewing",
  "offer",
  "archived",
] as const;

export const PIPELINE_NAMES: Record<string, string> = {
  interested: "意向",
  applied: "已投递",
  interviewing: "面试中",
  offer: "Offer",
  archived: "归档",
};

// 本地日历日（用户视角的「今天」），与后端 UTC 口径只在跨日零点附近有差异。
export function localDateIn(days = 0) {
  const now = new Date();
  now.setDate(now.getDate() + days);
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

// 截止日逾期按本地日历日判断。
export function isDueOverdue(due: string | null | undefined) {
  if (!due) return false;
  return due < localDateIn(0);
}
