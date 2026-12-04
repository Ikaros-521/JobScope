import type { AgentJobAction } from "../api";

// Agent 内部动作卡（2026-11-23；2026-12-04 加 interview_job）：assess_job / optimize_resume /
// interview_job。卡片随消息落库、自包含岗位信息；点击直接导航到岗位研究/简历工坊/模拟面试，
// 真正的执行在目标页由用户二次发起——卡片只是跳转授权点。
export function JobActionCard({
  action,
  disabled,
  onOpenJob,
  onWorkshop,
  onOpenInterview,
}: {
  action: AgentJobAction;
  disabled?: boolean;
  onOpenJob?: (jobId: string) => void;
  onWorkshop?: (prefill: {
    jobId: string;
    company: string;
    jobTitle: string;
    instructions?: string;
  }) => void;
  onOpenInterview?: (jobId: string) => void;
}) {
  const isAssess = action.type === "assess_job";
  const isInterview = action.type === "interview_job";
  const blocked =
    disabled ||
    (isAssess ? !onOpenJob : isInterview ? !onOpenInterview : !onWorkshop);
  const heading = isAssess
    ? "适配评估卡片"
    : isInterview
      ? "模拟面试卡片"
      : "简历优化卡片";
  const detail = isInterview ? action.reason : isAssess ? action.reason : action.instructions;
  return (
    <section className="scope-expansion-card" aria-label={heading}>
      <div className="scope-expansion-heading">
        <span aria-hidden="true">{isAssess ? "◎" : isInterview ? "◈" : "✎"}</span>
        <strong>{heading}</strong>
      </div>
      <span className="scope-expansion-target">
        {action.company || "未标注公司"} · {action.title || action.job_id}
      </span>
      {detail && <p>{detail}</p>}
      <button
        type="button"
        className="button secondary small"
        disabled={blocked}
        onClick={() => {
          if (isAssess) onOpenJob?.(action.job_id);
          else if (isInterview) onOpenInterview?.(action.job_id);
          else
            onWorkshop?.({
              jobId: action.job_id,
              company: action.company,
              jobTitle: action.title,
              instructions: action.instructions,
            });
        }}
      >
        {isAssess
          ? "前往岗位研究 · 启动适配评估"
          : isInterview
            ? "前往模拟面试 · 用该岗位出题"
            : "前往简历工坊 · 按该岗位优化"}
      </button>
      <small>
        {isAssess
          ? "评估在岗位研究页执行（消耗模型调用），本对话内未运行"
          : isInterview
            ? "出题与面试流程在面试间由你发起，本对话内未出题"
            : "优化产出需在工坊逐条审阅确认后才保存，不会直接改写简历"}
      </small>
    </section>
  );
}
