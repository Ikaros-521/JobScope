import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorMessage } from "../api";
import type { Job, PageInfo } from "../api";
import { jobQuery } from "./shared";
import { emptyPage } from "../Pagination";

// 岗位列表状态线程（2026-11-28 自 JobResearch.tsx 抽出）：筛选、分页、竞态令牌与
// 本地行级补丁。跨视图信号（favoritesTick/refreshTick）仍由组件消费后调 loadJobs。
export type JobFilters = {
  q: string;
  location: string;
  source: string;
  salaryMin: string;
  salaryMax: string;
  starred: boolean;
  // 决策信息筛选与排序（2026-12-06 批次 2）：管线状态/JD 完整/已评估 + 排序键。
  pipeline: string;
  jdComplete: boolean;
  /** 三态：null=不过滤；true=只看已评估；false=只看未评估（待决策队列用）。 */
  hasReport: boolean | null;
  order: string;
  /** 待决策队列（2026-12-12 批次 7B）：口径与今日概览一致，见 jobQuery。 */
  decideOpen: boolean;
};

export function useJobList(options: {
  onTotalChange: (total: number) => void;
}) {
  const [jobs, setJobs] = useState<Job[]>([]);
  const [jobsInfo, setJobsInfo] = useState<PageInfo>(emptyPage);
  const [jobsTotal, setJobsTotal] = useState(0);
  // 首次岗位列表未回前保持骨架屏：App 的全局 loading 只覆盖元数据，列表另有自己的就绪位。
  const [jobsLoading, setJobsLoading] = useState(true);
  // 列表读取失败的原因（批次 3）：此前读失败后列表为空且没有任何提示（首载还是未处理的
  // Promise 拒绝）；现在记下原因，列表空时由视图显示错误态 + 重试。
  const [jobsError, setJobsError] = useState("");
  const jobFilters = useRef<JobFilters>({
    q: "",
    location: "",
    source: "",
    salaryMin: "",
    salaryMax: "",
    starred: false,
    pipeline: "",
    jdComplete: false,
    hasReport: null,
    order: "",
    decideOpen: false,
  });
  const jobsRequest = useRef(0);

  const loadJobs = useCallback(
    async (filters = jobFilters.current, page = 1) => {
      jobFilters.current = filters;
      const params = jobQuery(filters);
      params.set("page", String(page));
      const token = ++jobsRequest.current;
      try {
        const data = await api<PageInfo & { jobs: Job[] }>(
          `/jobs?${params.toString()}`,
        );
        if (token === jobsRequest.current) {
          setJobs(data.jobs);
          setJobsInfo(data);
          setJobsError("");
          const active = filters;
          if (
            !active.q &&
            !active.location &&
            !active.source &&
            !active.salaryMin &&
            !active.salaryMax &&
            !active.starred &&
            !active.pipeline &&
            !active.jdComplete &&
            !active.hasReport &&
            !active.order &&
            !active.decideOpen
          ) {
            setJobsTotal(data.total);
            options.onTotalChange(data.total);
          }
        }
        return data.jobs;
      } catch (err) {
        // 记下原因后照常抛出：调用方（筛选 / 刷新的 perform）的 toast 行为不变
        if (token === jobsRequest.current) setJobsError(errorMessage(err));
        throw err;
      }
    },
    [options.onTotalChange],
  );

  useEffect(() => {
    loadJobs()
      .catch(() => {
        /* 已落 jobsError，视图显示错误态 */
      })
      .finally(() => setJobsLoading(false));
  }, [loadJobs]);

  // 行级补丁（星标/管线状态/跟进信息）：乐观更新列表条目，详情侧由组件同步。
  function patchLocalJob(id: string, patch: Partial<Job>) {
    setJobs((list) =>
      list.map((entry) => (entry.id === id ? { ...entry, ...patch } : entry)),
    );
  }

  return {
    jobs,
    jobsInfo,
    jobsTotal,
    jobsLoading,
    jobsError,
    jobFilters,
    loadJobs,
    patchLocalJob,
  };
}
