import { useEffect, useRef, useState } from "react";
import {
  activateLlmChannel,
  getChannels,
  post,
  saveLlmChannel,
} from "./api";
import type { Channel } from "./api";
import { toast } from "./toast";

// 快速模型配置卡（2026-12-04）：无模型引导（今日概览入口区 / 全局对话欢迎态）里展开的迷你表单——
// 服务商预设 + 地址 + 密钥 + 模型名，测试通过后一键「保存并启用」（建渠道并设为对话默认）。
// 与设置中心三步向导共用同一批服务端端点（预设目录 / 连接测试 / 渠道保存 / 激活），复杂场景
// （多渠道、功能绑定、向量模型）仍引导去设置中心；这里只解决「最快让 Agent 跑起来」。
type TestOutcome = {
  duration_ms: number;
  dimensions: number | null;
  adjusted_max_output?: number | null;
};

export function QuickModelSetup({
  onConfigured,
  onOpenFullSettings,
}: {
  // 保存启用成功后由上层刷新 modelConfigured（App.refreshMetadata）
  onConfigured: () => Promise<void> | void;
  onOpenFullSettings: () => void;
}) {
  const [catalog, setCatalog] = useState<Channel[] | null>(null);
  const [presetId, setPresetId] = useState("custom");
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [protocol, setProtocol] = useState<"openai" | "anthropic">("openai");
  const [key, setKey] = useState("");
  const [model, setModel] = useState("");
  const [busy, setBusy] = useState("");
  const tested = useRef(false);

  useEffect(() => {
    let active = true;
    getChannels()
      .then((data) => {
        if (active) setCatalog(data.channels);
      })
      .catch(() => {
        /* 目录拉不到时仍可手填自定义渠道 */
        if (active) setCatalog([]);
      });
    return () => {
      active = false;
    };
  }, []);

  const preset = (catalog ?? []).find((item) => item.id === presetId) ?? null;
  const modelOptions = preset?.models ?? [];

  function choosePreset(id: string) {
    const item = (catalog ?? []).find((entry) => entry.id === id);
    setPresetId(id);
    tested.current = false;
    if (!item) return; // 自定义：只清预设相关字段
    setProtocol(item.protocol);
    setUrl(item.url);
    setName((current) => (!current ? item.name : current));
    setModel("");
  }

  function fieldDirty() {
    tested.current = false;
  }

  async function testConnection() {
    if (!url.trim() || !model.trim()) {
      toast("请先填写服务地址和模型名称", "error");
      return;
    }
    setBusy("test");
    try {
      const result = await post<TestOutcome>("/settings/models/test", {
        target: "llm",
        config: {
          mode: "remote",
          channel: presetId,
          protocol,
          url: url.trim(),
          model: model.trim(),
          key: key.trim(),
          clear_key: false,
        },
      });
      tested.current = true;
      toast(
        `连接成功 · ${result.duration_ms} ms${result.adjusted_max_output ? `；已按上游实测把最大输出调整为 ${result.adjusted_max_output.toLocaleString("zh-CN")}` : ""}`,
      );
    } catch (err) {
      tested.current = false;
      toast((err as Error).message || "测试失败", "error");
    } finally {
      setBusy("");
    }
  }

  async function saveAndActivate() {
    if (!url.trim() || !model.trim()) {
      toast("请先填写服务地址和模型名称", "error");
      return;
    }
    setBusy("save");
    try {
      const created = await saveLlmChannel({
        name: name.trim() || preset?.name || "快速配置渠道",
        channel: presetId,
        protocol,
        url: url.trim(),
        model: model.trim(),
        models: modelOptions.length ? modelOptions : [model.trim()],
        key: key.trim(),
      });
      await activateLlmChannel(created.channel.id);
      toast(`模型已启用：「${created.channel.name} · ${model.trim()}」`);
      await onConfigured();
    } catch (err) {
      toast((err as Error).message || "保存失败", "error");
    } finally {
      setBusy("");
    }
  }

  return (
    <div className="quick-model-setup">
      <div className="quick-model-row">
        <label className="field-label" htmlFor="quick-model-preset">
          服务商
        </label>
        <select
          id="quick-model-preset"
          value={presetId}
          onChange={(event) => choosePreset(event.target.value)}
        >
          <option value="custom">自定义（OpenAI 兼容等）</option>
          {(catalog ?? []).map((item) => (
            <option key={item.id} value={item.id}>
              {item.name}
            </option>
          ))}
        </select>
      </div>
      {preset?.note && <p className="field-help">{preset.note}</p>}
      <div className="quick-model-grid">
        <div>
          <label className="field-label" htmlFor="quick-model-url">
            服务地址
          </label>
          <input
            id="quick-model-url"
            value={url}
            onChange={(event) => {
              setUrl(event.target.value);
              fieldDirty();
            }}
            placeholder="https://api.example.com/v1"
            autoComplete="off"
            spellCheck={false}
          />
        </div>
        <div>
          <label className="field-label" htmlFor="quick-model-key">
            API 密钥
          </label>
          <input
            id="quick-model-key"
            type="password"
            value={key}
            onChange={(event) => {
              setKey(event.target.value);
              fieldDirty();
            }}
            placeholder="仅保存在本机"
            autoComplete="off"
          />
        </div>
        <div>
          <label className="field-label" htmlFor="quick-model-name">
            模型名称
          </label>
          <input
            id="quick-model-name"
            value={model}
            onChange={(event) => {
              setModel(event.target.value);
              fieldDirty();
            }}
            placeholder={modelOptions[0] ?? "例如 glm-4-flash"}
            list="quick-model-options"
            autoComplete="off"
          />
          {modelOptions.length > 0 && (
            <datalist id="quick-model-options">
              {modelOptions.map((item) => (
                <option key={item} value={item} />
              ))}
            </datalist>
          )}
        </div>
      </div>
      <div className="quick-model-actions">
        <button
          type="button"
          className="button secondary small"
          disabled={Boolean(busy)}
          onClick={() => void testConnection()}
        >
          {busy === "test" ? "正在测试…" : "测试连接"}
        </button>
        <button
          type="button"
          className="button primary small"
          disabled={Boolean(busy)}
          onClick={() => void saveAndActivate()}
        >
          {busy === "save" ? "正在保存…" : "保存并启用"}
        </button>
        <button
          type="button"
          className="text-button"
          onClick={onOpenFullSettings}
        >
          完整设置
        </button>
      </div>
    </div>
  );
}
