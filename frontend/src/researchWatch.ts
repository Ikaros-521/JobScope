import {
  getTask,
  isQueuedTask,
  taskPollBudget,
  type PatchJobsResult,
  type Task,
} from "./api";

// 标星 / 设管线状态后的提示：把后端实际起了多少后台作业如实带出来（没起就不提）。
// 岗位研究、收藏夹、今日页三处的收藏 / 状态入口共用，文案只留这一份。
export function trackedFeedback(result: PatchJobsResult, base: string): string {
  const analysis = result.auto_analysis_started || 0;
  const research = result.auto_research_started || 0;
  const parts = [base];
  if (analysis)
    parts.push(
      analysis === 1
        ? "评估适配已在后台开始"
        : `${analysis} 个的评估适配已在后台开始`,
    );
  if (research)
    parts.push(
      research === 1
        ? "这家公司的求职参考正在后台补齐"
        : `${research} 家公司的求职参考正在后台补齐`,
    );
  return parts.join("；");
}

export type ResearchProgress = {
  done: number;
  total: number;
  // 正在排队等项目浏览器的步数（位次与取消入口在顶栏「浏览器队列」芯片）。
  queued: number;
};

export type ResearchWatchResult = {
  progress: ResearchProgress;
  // 到达终态的任务（调用方据此逐条提示失败原因）。
  finals: Task[];
  // 预算用完时仍在途的任务：如实告诉用户去采集记录看，不假装完成。
  unfinished: Pick<Task, "id" | "source">[];
};

// 一键完备任务的进度跟踪（2026-12-11 易用性批次 4）：手动「一键完备」、参考面板的「一键补齐」、
// 标星 / 已投递触发的后台补齐，三处跟的是同一批任务记录，轮询逻辑只留这一份。
// 排队等浏览器的轮次不计入 taskPollBudget 的次数上限（那是正常排队，不是超时）；预算用完即收尾。
export async function watchResearchTasks(
  tasks: Pick<Task, "id" | "source">[],
  onProgress: (progress: ResearchProgress) => void,
): Promise<ResearchWatchResult> {
  const queued = new Set<string>();
  let done = 0;
  let announced = "";
  const announce = () => {
    const signature = `${done}/${queued.size}`;
    if (signature === announced) return;
    announced = signature;
    onProgress({ done, total: tasks.length, queued: queued.size });
  };
  const finals: Task[] = [];
  const unfinished: Pick<Task, "id" | "source">[] = [];
  await Promise.all(
    tasks.map(async (initial) => {
      const budget = taskPollBudget(300);
      let latest: Task | null = null;
      while (budget.tick(latest)) {
        await new Promise((resolve) =>
          setTimeout(resolve, budget.delay(latest, 2000)),
        );
        const { task } = await getTask(initial.id);
        latest = task;
        if (isQueuedTask(task)) {
          queued.add(initial.id);
          announce();
          continue;
        }
        queued.delete(initial.id);
        if (task.status !== "running" && task.status !== "pending") {
          done += 1;
          finals.push(task);
          announce();
          return;
        }
        announce();
      }
      unfinished.push({ id: initial.id, source: initial.source });
      announce();
    }),
  );
  return {
    progress: { done, total: tasks.length, queued: queued.size },
    finals,
    unfinished,
  };
}
