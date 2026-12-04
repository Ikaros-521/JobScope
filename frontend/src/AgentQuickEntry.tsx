import { useRef, useState } from "react";
import type { FormEvent } from "react";
import { Icon } from "./Icon";
import { BasicModeGuide } from "./BasicModeGuide";

// 今日概览顶部的 Agent 快捷入口（2026-12-04）：AI 模式下 Agent 是第一入口——今日页第一屏给一条
// 紧凑横条（输入即发起全局对话新会话）+ 六类任务模板 chips。无模型时退化为「基础模式」引导：
// 输入框保留草稿（配置后可发），下方明示采集/规则分析等不依赖模型的能力与快速配置入口。
export type BasicModeTarget = "sources" | "jobs" | "evidence" | "favorites";

// 六类任务模板：占位符「　」留给用户补关键词；今日入口点击只填模板不直接发送，
// 全局对话欢迎态复用同一份清单直接发送。
export const AGENT_QUICK_PROMPTS: { label: string; prompt: string }[] = [
  { label: "岗位采集", prompt: "帮我采集 Boss 上「　」方向的岗位 20 条，采集完告诉我薪资分布" },
  { label: "公司调研", prompt: "帮我调研「公司名」：先核实工商主体，再看在招岗位和薪资水平" },
  { label: "岗位评估", prompt: "帮我在库里找适合我的岗位，挑最合适的 3 个说明理由并给评估建议" },
  { label: "投递复盘", prompt: "复盘我最近的投递漏斗：各环节转化率怎么样，最低的一环该怎么改" },
  { label: "偏好匹配", prompt: "按我的求职偏好粗排库内岗位，逐条说明命中与缺命中的情况" },
  { label: "今日安排", prompt: "我今天该干什么？结合待办、行动处方和备战计划给一个安排" },
];

export function AgentQuickEntry({
  modelConfigured,
  onAskAgent,
  onNavigate,
  onOpenFullSettings,
  onConfigured,
}: {
  modelConfigured: boolean;
  // 有模型时回车直接发起（openGlobalAgent：新会话 + 预填）
  onAskAgent: (prompt: string) => void;
  onNavigate: (target: BasicModeTarget) => void;
  onOpenFullSettings: () => void;
  onConfigured: () => Promise<void> | void;
}) {
  const [text, setText] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);

  function submit(event: FormEvent) {
    event.preventDefault();
    const prompt = text.trim();
    if (!prompt) return;
    if (!modelConfigured) return; // 无模型态按钮文案已引导配置，这里不发起
    onAskAgent(prompt);
    setText("");
  }

  return (
    <section className="agent-quick-entry paper-panel" aria-label="AI 求职管家">
      <div className="agent-entry-head">
        <span className="agent-entry-icon" aria-hidden="true">
          <Icon name="chat" size={16} />
        </span>
        <strong>AI 求职管家</strong>
        <span className="agent-entry-hint">
          {modelConfigured
            ? "采集、调研、评估、复盘——直接吩咐"
            : "配置模型后即可对话；基础能力见下方"}
        </span>
      </div>
      <form className="agent-entry-form" onSubmit={submit}>
        <input
          ref={inputRef}
          value={text}
          onChange={(event) => setText(event.target.value)}
          placeholder="问点什么，或让 Agent 干活…"
          aria-label="向 AI 求职管家提问"
          maxLength={2000}
        />
        {modelConfigured ? (
          <button type="submit" className="button primary small" disabled={!text.trim()}>
            发起对话
          </button>
        ) : (
          <button
            type="button"
            className="button secondary small"
            title="先在下方快速配置模型，草稿会保留"
            onClick={onOpenFullSettings}
          >
            配置模型后发送
          </button>
        )}
      </form>
      <div className="agent-entry-chips">
        {AGENT_QUICK_PROMPTS.map((item) => (
          <button
            key={item.label}
            type="button"
            className="agent-entry-chip"
            onClick={() => {
              setText(item.prompt);
              inputRef.current?.focus();
            }}
          >
            {item.label}
          </button>
        ))}
      </div>
      {!modelConfigured && (
        <BasicModeGuide
          onNavigate={onNavigate}
          onOpenFullSettings={onOpenFullSettings}
          onConfigured={onConfigured}
        />
      )}
    </section>
  );
}
