import { openAnalyzeStream, startAnalyzeBatch, startAnalyzeRun } from "../api";
import { toast } from "../toast";

// 一键评估（2026-12-06 批次 2 D2）：标星 toast 的动作按钮与收藏页批量按钮共用。
// run 完成由 SSE done 帧感知并回调刷新；断流不提示失败——评估在后台继续跑，
// 报告落库后刷新列表自然出现适配分，误报失败反而让人重跑。

/** 单岗位快速评估：规则版（无模型）同步返回报告；模型版起后台 run 并挂 done 监听。 */
export function quickAnalyzeJob(jobId: string, onDone?: () => void) {
  void startAnalyzeRun(jobId)
    .then((data) => {
      if (data.report) {
        toast(
          data.report.score != null
            ? `适配评估完成：${Math.round(data.report.score)} 分（主观参考）`
            : "规则版评估完成：仅词项核对，未出综合分",
        );
        onDone?.();
        return;
      }
      if (!data.run_id) return;
      const source = openAnalyzeStream(data.run_id, (event) => {
        if (event === "done") {
          source.close();
          toast("适配评估完成，岗位卡已更新适配分");
          onDone?.();
        }
      });
      source.addEventListener("error", () => source.close());
      toast("评估已开始（约 1–2 分钟），完成后岗位卡显示适配分");
    })
    .catch((err: Error) => toast(err.message, "error"));
}

/** 批量评估：POST /api/analyze/batch（后端逐岗起 run），结果按跳过原因汇总提示。 */
export async function analyzeBatch(jobIds: string[]): Promise<void> {
  const data = await startAnalyzeBatch(jobIds);
  const parts: string[] = [];
  if (data.started) parts.push(`已开始 ${data.started} 个评估`);
  if (data.skipped_has_report) parts.push(`${data.skipped_has_report} 个已评过`);
  if (data.skipped_no_jd) parts.push(`${data.skipped_no_jd} 个缺完整 JD`);
  if (data.skipped_no_resume) parts.push(`${data.skipped_no_resume} 个缺简历`);
  if (data.skipped_cap) parts.push(`${data.skipped_cap} 个超出今日上限`);
  toast(
    parts.length
      ? parts.join("，")
      : "没有可评估的岗位（需要完整 JD 且未评过）",
  );
}
