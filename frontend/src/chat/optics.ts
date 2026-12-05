// 光学组件的纯函数层：试管 / 星辰滑块 / 切工水晶共用，不依赖 React，便于单独推演。
//
// 视觉语言借鉴 Obsidian Prism（上下文试管·推理滑块·切工水晶）的交互与观感，实现为净室重写
// （SVG + CSS，无 WebGL、无新增依赖），配色并入本站的浅色令牌体系。

import type {
  ContextUsage,
  QuotaChannel,
  QuotaSnapshot,
  QuotaWindow,
  ReasoningLevel,
  ReasoningOptions,
} from "../api";

// 线格式定义在 api.ts（与后端 usage_ledger.py / reasoning.py 的字段口径一一对应）；这里转出，
// 让光学组件只依赖 ./optics 一个入口。
export type { QuotaChannel, QuotaSnapshot, QuotaWindow, ReasoningLevel, ReasoningOptions };

export type ContextSlice = {
  key: string;
  label: string;
  tokens: number;
  // 口径说明：这一片是怎么量出来的（字符折算估算 / 模型回传实测）。
  note?: string;
};

export function tokensLabel(value: number): string {
  const abs = Math.abs(value);
  if (abs >= 1_000_000) return `${(value / 1_000_000).toFixed(abs >= 10_000_000 ? 0 : 2).replace(/\.?0+$/, "")}M`;
  if (abs >= 10000) return `${Math.round(value / 1000)}k`;
  if (abs >= 1000) return `${(value / 1000).toFixed(1)}k`;
  return String(Math.round(value));
}

// 85% 起示警、60% 起提醒：与压缩上下的既有阈值口径一致，试管的液色与文案同步换档。
export function vialTone(percent: number): "ok" | "warning" | "danger" {
  return percent >= 85 ? "danger" : percent >= 60 ? "warning" : "ok";
}

// Orchestrator 类模型（名字里带 orchestrator / 编排 / 调度）的推理条渲染为切工水晶，
// 其余模型为星辰滑块——沿用参考实现的判定口径。
const ORCHESTRATOR = /orchestrator|编排|调度/i;

export function isOrchestrator(model: string): boolean {
  return ORCHESTRATOR.test(model || "");
}

// 档位在轨道上的位置：首档贴左端、末档贴右端，中间均分；只有一档时居中。
export function tierPosition(index: number, count: number): number {
  if (count <= 1) return 50;
  return (index / (count - 1)) * 100;
}

// 指针横坐标 → 最近的档位序号。
export function nearestTier(ratio: number, count: number): number {
  if (count <= 1) return 0;
  return Math.min(count - 1, Math.max(0, Math.round(ratio * (count - 1))));
}

export type StarDot = { x: number; y: number; size: number; delay: number; duration: number };

// 轨道里的星尘：位置 / 大小 / 相位由确定性散列给出，同一档位数每次渲染完全一致
// （不闪不跳，也让冒烟脚本能稳定截图）。
export function starField(count: number, seed = 11): StarDot[] {
  const dots: StarDot[] = [];
  for (let index = 0; index < count; index += 1) {
    const noise = (salt: number) => {
      const value = Math.sin((index + 1) * 12.9898 + (seed + salt) * 78.233) * 43758.5453;
      return value - Math.floor(value);
    };
    dots.push({
      x: 4 + noise(1) * 92,
      y: 18 + noise(2) * 64,
      size: 1.5 + noise(3) * 1.6,
      delay: -noise(4) * 6,
      duration: 3.6 + noise(5) * 3.2,
    });
  }
  return dots;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  const total = Math.max(0, Math.round(seconds));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (days > 0) return `${days} 天 ${hours} 小时`;
  if (hours > 0) return `${hours} 小时 ${minutes} 分`;
  return `${Math.max(1, minutes)} 分`;
}

export function formatClock(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
}

export const QUOTA_UNIT_LABEL = { requests: "次请求", tokens: "tokens" } as const;
export const QUOTA_STATUS_LABEL: Record<QuotaWindow["status"], string> = {
  idle: "尚未使用",
  ok: "充裕",
  tight: "偏快",
  exhausted: "已用尽",
};

// 上下文切片：服务端按与发起对话同一份组装计量（/api/chat/context-usage）的各段字符数，
// 按同一比率折算成 token；当前输入由前端按输入框 / 本轮问题折算后传入。
// 全部是字符折算的估算——每片都带 note 说明口径，不冒充实测。
export function contextSlices(usage: ContextUsage, questionTokens: number): ContextSlice[] {
  const tokens = (chars: number) => Math.ceil(chars / usage.chars_per_token);
  const note = "按字符折算估算";
  return [
    { key: "system", label: "系统提示", tokens: tokens(usage.system_characters), note },
    { key: "tools", label: `工具声明 · ${usage.tools} 个`, tokens: tokens(usage.tools_characters), note },
    { key: "checkpoint", label: "摘要检查点", tokens: tokens(usage.checkpoint_characters), note },
    {
      key: "history",
      label: `最近 ${usage.history_messages} 条历史`,
      tokens: tokens(usage.history_characters),
      note,
    },
    { key: "input", label: "当前输入", tokens: questionTokens, note },
  ];
}
