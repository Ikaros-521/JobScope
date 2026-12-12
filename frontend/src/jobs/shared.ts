import type { Job } from "../api";

// 岗位研究页的纯助手：检索参数序列化与来源展示名（2026-11-28 自 JobResearch.tsx 拆出）。
// pipeline/jdComplete/hasReport/order（2026-12-06 批次 2）：列表直显决策信息后的筛选与排序；
// /jobs/ids 等共用端点不认识这些键时 FastAPI 会忽略，向后兼容。
export function jobQuery(filters: {
  q: string;
  location: string;
  source: string;
  salaryMin: string;
  salaryMax: string;
  starred?: boolean;
  pipeline?: string;
  jdComplete?: boolean;
  /** 三态（2026-12-09 修正）：null=不过滤；true=只看已评估；false=只看未评估（待决策队列用）。
   * 此前 false 会随默认草稿一直发出去，把已评估岗位从默认列表里藏掉。 */
  hasReport?: boolean | null;
  order?: string;
  /** 待决策队列（2026-12-12 批次 7B）：与今日概览同一份口径——未收藏、不在管线、没判不投、
   * 不在稍后期内；成员判定在后端 decide_queue 一处。 */
  decideOpen?: boolean;
}) {
  const params = new URLSearchParams({
    q: filters.q,
    location: filters.location,
    source: filters.source,
  });
  if (filters.salaryMin)
    params.set(
      "salary_min",
      String(Math.round(Number(filters.salaryMin) * 1000)),
    );
  if (filters.salaryMax)
    params.set(
      "salary_max",
      String(Math.round(Number(filters.salaryMax) * 1000)),
    );
  if (filters.starred) params.set("starred", "true");
  if (filters.pipeline) params.set("pipeline_status", filters.pipeline);
  if (filters.jdComplete) params.set("jd_complete", "true");
  if (filters.hasReport === true) params.set("has_report", "true");
  else if (filters.hasReport === false) params.set("has_report", "false");
  if (filters.order) params.set("order", filters.order);
  if (filters.decideOpen) params.set("decide", "open");
  return params;
}
export const transportNames: Record<string, string> = {
  http_api: "接口",
  browser_page: "需浏览器",
  company_web: "网页快查",
  manual: "手动",
};
export function needsFullJd(job: Job) {
  return (
    job.description_status === "listing" ||
    (["boss", "zhaopin"].includes(job.source) &&
      job.description_status !== "complete")
  );
}
