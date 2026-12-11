import { useEffect, useState } from "react";
import { getSystemSettings, saveSystemSettings } from "./api";
import type { SystemSettings } from "./api";

// 系统设置的模块级共享 store：整站只拉取一次，设置页、聊天工作区、输入框共享同一份缓存。
// 写入走乐观更新 + 后台 PUT；失败回滚并抛错，由调用方 toast。
const DEFAULTS: SystemSettings = {
  chat_display_mode: "merged",
  show_reasoning: true,
  agent_limits: {
    max_model_calls: 60,
    max_tool_calls: 50,
    context_characters: 160000,
    max_seconds: 900,
  },
  market_source: "official",
  agent_fallback_channel: "",
  chat_memory_enabled: true,
  // 上下文自动压缩与每日自动备份（2026-12-05 审计交付），默认开启。
  chat_auto_compress: true,
  backup_auto_daily: true,
  auto_prune_enabled: true,
  // 标星即评估（批次 2 D2）：默认开，可在设置中心关闭。
  auto_analyze_on_star: true,
  // 标星即补齐求职参考（批次 4 D）：默认开。保存时发的是服务器返回的整份设置（见 updateSystemSettings），
  // 所以这里的默认值不会在后端还没重启时被硬塞进请求。
  auto_research_on_star: true,
  asr_model: "small",
  experience_keep_media: false,
  tts_engine: "edge-tts",
  tts_voice: "zh-CN-XiaoxiaoNeural",
  tts_rate: "+0%",
};

let current: SystemSettings = {
  ...DEFAULTS,
  agent_limits: { ...DEFAULTS.agent_limits },
};
const listeners = new Set<() => void>();
let loadPromise: Promise<void> | null = null;

function emit() {
  listeners.forEach((listener) => listener());
}

export function ensureSystemSettings(): Promise<void> {
  if (!loadPromise) {
    loadPromise = getSystemSettings()
      .then((settings) => {
        current = settings;
        emit();
      })
      .catch(() => {
        /* 拉取失败保持默认值，不阻塞渲染 */
      });
  }
  return loadPromise;
}

export function useSystemSettings(): SystemSettings {
  const [settings, setSettings] = useState(current);
  useEffect(() => {
    const listener = () => setSettings(current);
    listeners.add(listener);
    void ensureSystemSettings();
    return () => {
      listeners.delete(listener);
    };
  }, []);
  return settings;
}

export async function updateSystemSettings(
  patch: Partial<SystemSettings>,
): Promise<SystemSettings> {
  const previous = current;
  current = {
    ...current,
    ...patch,
    agent_limits: { ...current.agent_limits, ...(patch.agent_limits || {}) },
  };
  emit();
  try {
    current = await saveSystemSettings(current);
  } catch (err) {
    current = previous;
    emit();
    throw err;
  }
  emit();
  return current;
}
