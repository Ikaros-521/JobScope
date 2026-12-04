import { useState } from "react";
import { Icon } from "./Icon";
import { QuickModelSetup } from "./QuickModelSetup";

// 基础模式引导（2026-12-04）：未配置模型时在 Agent 入口处明示「哪些还能用」——采集、规则评估、
// 公司参考分、投递漏斗、偏好匹配都不依赖模型；同时给快速配置入口。共享于今日概览入口区与
// 全局对话欢迎态。
const BASIC_CAPABILITIES: {
  label: string;
  title: string;
  target:
    | "sources"
    | "jobs"
    | "evidence"
    | "favorites";
}[] = [
  { label: "数据采集", title: "采集岗位与公司信号（纯爬虫，不需要模型）", target: "sources" },
  { label: "规则评估", title: "岗位适配的词面规则版分析", target: "jobs" },
  { label: "公司参考分", title: "本地规则计分的公司可靠度参考", target: "evidence" },
  { label: "投递漏斗", title: "管线转化与归因统计（纯本地数据）", target: "favorites" },
  { label: "偏好匹配", title: "按已启用偏好的确定性粗排", target: "jobs" },
];

export function BasicModeGuide({
  onNavigate,
  onOpenFullSettings,
  onConfigured,
}: {
  onNavigate: (target: "sources" | "jobs" | "evidence" | "favorites") => void;
  onOpenFullSettings: () => void;
  // 配置成功后由上层刷新 modelConfigured，引导块随之消失
  onConfigured: () => Promise<void> | void;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <div className="basic-mode-guide">
      <div className="basic-mode-head">
        <Icon name="chat" size={16} />
        <span>
          还没有配置模型——对话 Agent 暂不可用，但采集与分析的基础能力不受影响：
        </span>
      </div>
      <div className="basic-mode-chips">
        {BASIC_CAPABILITIES.map((item) => (
          <button
            key={item.label}
            type="button"
            className="basic-mode-chip"
            title={item.title}
            onClick={() => onNavigate(item.target)}
          >
            {item.label}
          </button>
        ))}
      </div>
      <div className="basic-mode-actions">
        <button
          type="button"
          className="button primary small"
          aria-expanded={expanded}
          onClick={() => setExpanded((current) => !current)}
        >
          {expanded ? "收起快速配置" : "快速配置模型"}
        </button>
        <button type="button" className="text-button" onClick={onOpenFullSettings}>
          去设置中心
        </button>
      </div>
      {expanded && (
        <QuickModelSetup
          onConfigured={async () => {
            await onConfigured();
            setExpanded(false);
          }}
          onOpenFullSettings={onOpenFullSettings}
        />
      )}
    </div>
  );
}
