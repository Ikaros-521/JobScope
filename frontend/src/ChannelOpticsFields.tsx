import { useEffect, useMemo, useState } from "react";
import { getReasoningPresets } from "./api";
import type { ReasoningPreset } from "./api";

// 渠道表单的光学区：推理档位映射（预设一键填入 + JSON 可改 + 默认档）与用量配额（5 小时 / 周度）。
//
// 表单态放在父级 Draft 里，本组件只渲染与回传变更——保存前的 JSON 语法校验在父级 save()，
// 形状校验（档位键 / 参数大小）交给后端，422 文案直接进 toast。

export type QuotaDraft = {
  unit: "requests" | "tokens";
  five_hour: number | "";
  weekly: number | "";
};

type Changes = {
  reasoningText?: string;
  reasoning_default?: string;
  quota?: QuotaDraft;
};

type Props = {
  // 映射的 JSON 原文（空串 = 未配置）：保留原文才能容忍输入中途的非法状态，保存时统一解析。
  reasoningText: string;
  reasoningDefault: string;
  quota: QuotaDraft;
  onChange: (changes: Changes) => void;
};

const QUOTA_UNIT_OPTIONS: { value: QuotaDraft["unit"]; label: string }[] = [
  { value: "requests", label: "按请求次数" },
  { value: "tokens", label: "按 token 用量" },
];

export function ChannelOpticsFields({
  reasoningText,
  reasoningDefault,
  quota,
  onChange,
}: Props) {
  const [presets, setPresets] = useState<Record<string, ReasoningPreset> | null>(
    null,
  );
  useEffect(() => {
    let cancelled = false;
    getReasoningPresets()
      .then((items) => {
        if (!cancelled) setPresets(items);
      })
      .catch(() => {
        /* 预设拉不到就只剩手写 JSON 一条路，不拦表单 */
      });
    return () => {
      cancelled = true;
    };
  }, []);
  // 档位键列表供「渠道默认」下拉用：解析失败时列表为空，下方给出提示。
  const levelKeys = useMemo(() => {
    if (!reasoningText.trim()) return [];
    try {
      const parsed = JSON.parse(reasoningText) as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed))
        return Object.keys(parsed as Record<string, unknown>);
    } catch {
      /* 语法错误走 broken 提示 */
    }
    return [];
  }, [reasoningText]);
  const broken = reasoningText.trim() !== "" && levelKeys.length === 0;
  return (
    <div className="optics-fields">
      <div className="optics-reasoning">
        <div className="optics-row">
          <div>
            <label className="field-label" htmlFor="channel-reasoning-preset">
              推理档位预设
            </label>
            <select
              id="channel-reasoning-preset"
              value=""
              disabled={!presets}
              onChange={(event) => {
                const preset = presets?.[event.target.value];
                if (preset)
                  onChange({
                    reasoningText: JSON.stringify(preset.levels, null, 2),
                    reasoning_default: "",
                  });
              }}
            >
              <option value="">
                {presets ? "选预设一键填入" : "预设加载中…"}
              </option>
              {presets &&
                Object.entries(presets).map(([key, preset]) => (
                  <option key={key} value={key}>
                    {preset.name}
                  </option>
                ))}
            </select>
          </div>
          <div>
            <label className="field-label" htmlFor="channel-reasoning-default">
              渠道默认档位
            </label>
            <select
              id="channel-reasoning-default"
              value={reasoningDefault}
              disabled={levelKeys.length === 0}
              onChange={(event) =>
                onChange({ reasoning_default: event.target.value })
              }
            >
              <option value="">
                {levelKeys.length ? "用第一档" : "未配置档位"}
              </option>
              {levelKeys.map((key) => (
                <option key={key} value={key}>
                  {key}
                </option>
              ))}
            </select>
          </div>
        </div>
        <label className="field-label" htmlFor="channel-reasoning">
          档位映射 <span className="muted">JSON：档位键 → 请求体参数片段</span>
        </label>
        <textarea
          id="channel-reasoning"
          className="optics-json"
          rows={6}
          value={reasoningText}
          spellCheck={false}
          aria-invalid={broken || undefined}
          placeholder={
            '例如：\n{\n  "off": { "thinking": { "type": "disabled" } },\n  "on": { "thinking": { "type": "enabled" } }\n}'
          }
          onChange={(event) => onChange({ reasoningText: event.target.value })}
        />
        <p className="field-help" role={broken ? "alert" : undefined}>
          {broken
            ? "映射不是合法 JSON，保存会被拦下；修正后再保存。"
            : "配置后对话输入框会出现推理滑块（随档位点亮星辰；Orchestrator 类模型显示为切工水晶）。预设只是起点，按所配模型删改。"}
        </p>
      </div>
      <div className="optics-quota">
        <div className="optics-row">
          <div>
            <label className="field-label" htmlFor="channel-quota-unit">
              配额口径
            </label>
            <select
              id="channel-quota-unit"
              value={quota.unit}
              onChange={(event) =>
                onChange({
                  quota: {
                    ...quota,
                    unit: event.target.value as QuotaDraft["unit"],
                  },
                })
              }
            >
              {QUOTA_UNIT_OPTIONS.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="field-label" htmlFor="channel-quota-five">
              5 小时限额
            </label>
            <input
              id="channel-quota-five"
              type="number"
              min={1}
              step={1}
              value={quota.five_hour}
              onChange={(event) =>
                onChange({
                  quota: {
                    ...quota,
                    five_hour:
                      event.target.value === "" ? "" : Number(event.target.value),
                  },
                })
              }
              placeholder="留空不设限"
            />
          </div>
          <div>
            <label className="field-label" htmlFor="channel-quota-weekly">
              每周限额
            </label>
            <input
              id="channel-quota-weekly"
              type="number"
              min={1}
              step={1}
              value={quota.weekly}
              onChange={(event) =>
                onChange({
                  quota: {
                    ...quota,
                    weekly:
                      event.target.value === "" ? "" : Number(event.target.value),
                  },
                })
              }
              placeholder="留空不设限"
            />
          </div>
        </div>
        <p className="field-help">
          按套餐限额填写后，对话输入框旁的用量浮窗会显示余量：窗口自该渠道首条调用起算、到期整窗重置；
          只统计本实例发出的调用，其他客户端的用量不计入。
        </p>
      </div>
    </div>
  );
}
