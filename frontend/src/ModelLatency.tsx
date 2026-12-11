import { useEffect, useState } from "react";
import {
  errorMessage,
  getUsageLatency,
  type LatencyFeature,
  type LatencySnapshot,
  type LatencyStats,
} from "./api";
import { useBackendReload } from "./backendStatus";
import { LoadError } from "./ui";

// 模型响应速度（2026-12-11 易用性批次 5）：台账里每次调用的首字 / 速度 / 推理占比 / 结局，
// 按发起调用的功能汇总。纯观测面板——「哪个功能慢、慢在首字还是出字、推理占多少」在这里看，
// 慢滴熔断的阈值与「按功能设推理档」的取舍都拿这里的数据定。

const RANGES = [24, 168] as const;

// 台账 error 列的短码 → 人话。http 状态码由 reasonText 单独拼。
const ERROR_NAMES: Record<string, string> = {
  timeout: "超时",
  transport: "连接中断",
  invalid: "返回内容无效",
  output_limit: "输出触顶",
  empty: "空回复",
  stopped: "用户停止",
};

function fmtDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms < 1000) return `${ms} 毫秒`;
  const seconds = ms / 1000;
  if (seconds < 60)
    return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} 秒`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} 分 ${Math.round(seconds - minutes * 60)} 秒`;
}

function fmtSpeed(tokensPerSecond: number | null): string {
  return tokensPerSecond === null
    ? "—"
    : `${Math.round(tokensPerSecond)} tok/s`;
}

function fmtShare(share: number | null): string {
  return share === null ? "—" : `${Math.round(share * 100)}%`;
}

function fmtClock(iso: string): string {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return iso;
  const now = new Date();
  const sameDay = at.toDateString() === now.toDateString();
  const clock = `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
  return sameDay ? clock : `${at.getMonth() + 1}/${at.getDate()} ${clock}`;
}

function reasonText(status: string, error: string): string {
  const label = status === "rejected" ? "拒收" : "失败";
  const reason = error.startsWith("http ")
    ? `上游 ${error.slice(5)}`
    : (ERROR_NAMES[error] ?? error);
  return `${label}：${reason || "原因未记录"}`;
}

function unfinishedText(stats: LatencyStats): string {
  return [
    stats.failed ? `${stats.failed} 失败` : "",
    stats.rejected ? `${stats.rejected} 拒收` : "",
    stats.stopped ? `${stats.stopped} 停止` : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

// 一条流的「首字」读数：正文首字为主，推理先行的时长挂在说明里。
function firstTextTitle(stats: LatencyStats): string | undefined {
  if (stats.first_text_p50 === null || stats.first_token_p50 === null)
    return undefined;
  return `首 token（含推理）中位 ${fmtDuration(stats.first_token_p50)}；正文首字与它之差是推理先行的等待`;
}

export function ModelLatency() {
  const [hours, setHours] = useState<number>(24);
  const [data, setData] = useState<LatencySnapshot | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true);
    getUsageLatency(hours)
      .then((value) => {
        if (!active) return;
        setData(value);
        setError(null);
      })
      .catch((err: unknown) => {
        if (active) setError(errorMessage(err, "暂时读不到模型响应记录。"));
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [hours, attempt]);
  // 后端恢复后自动重读（批次 3）：断连期间读不到的观测不该停在「读不出来」。
  useBackendReload(() => setAttempt((current) => current + 1));

  const rangeLabel = hours === 24 ? "近 24 小时" : "近 7 天";
  const statusLabels = new Map(
    (data?.statuses ?? []).map((item) => [item.status, item.label]),
  );
  const unfinished = data ? data.failed + data.rejected + data.stopped : 0;

  return (
    <section
      className="paper-panel binding-matrix latency-panel"
      aria-label="模型响应速度"
      aria-busy={loading}
    >
      <div className="section-heading">
        <div>
          <h2>响应速度</h2>
          <p className="latency-subtitle">
            {data
              ? `${data.hours === 24 ? "近 24 小时" : "近 7 天"} · ${data.calls} 次调用 · 更新于 ${fmtClock(data.server_time)}`
              : "按发起调用的功能汇总首字等待、出字速度与推理占比"}
          </p>
        </div>
        <div className="latency-heading-actions">
          <div className="pipeline-filter" role="group" aria-label="统计范围">
            {RANGES.map((range) => (
              <button
                key={range}
                type="button"
                className={`pipeline-filter-chip${hours === range ? " active" : ""}`}
                aria-pressed={hours === range}
                onClick={() => setHours(range)}
              >
                {range === 24 ? "24 小时" : "7 天"}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="text-button"
            onClick={() => setAttempt((current) => current + 1)}
          >
            {loading ? "读取中…" : "刷新"}
          </button>
        </div>
      </div>

      {error && data ? (
        <LoadError
          compact
          title="响应记录没能更新"
          message={error}
          onRetry={() => setAttempt((current) => current + 1)}
        />
      ) : null}

      {data === null && error ? (
        <LoadError
          title="暂时读不到模型响应记录"
          message={error}
          onRetry={() => setAttempt((current) => current + 1)}
        />
      ) : null}
      {data === null && !error ? (
        <p className="body-small muted latency-note" role="status">
          正在读取模型响应记录…
        </p>
      ) : null}

      {data && data.calls === 0 ? (
        <p className="body-small muted latency-note">
          {rangeLabel}
          还没有模型调用。用过对话、评估、面试等功能后，这里会显示每个功能的首字等待、出字速度和推理占比。
        </p>
      ) : null}

      {data && data.calls > 0 ? (
        <>
          <div className="model-status-strip latency-strip">
            <div className="model-metric primary" title={firstTextTitle(data)}>
              <span className="metric-label">正文首字（等待）</span>
              <strong className="metric-value">
                {fmtDuration(data.first_text_p50)}{" "}
                <small>p90 {fmtDuration(data.first_text_p90)}</small>
              </strong>
              <span className="metric-foot">
                {data.first_text_n
                  ? `${data.first_text_n} 次流式${data.first_token_p50 !== null ? ` · 首 token ${fmtDuration(data.first_token_p50)}` : ""}`
                  : "这段时间没有流式调用"}
              </span>
            </div>
            <div className="model-metric">
              <span className="metric-label">出字速度</span>
              <strong className="metric-value">
                {fmtSpeed(data.speed_p50)}{" "}
                {data.speed_n ? (
                  <small>中位 · p10 {fmtSpeed(data.speed_p10)}</small>
                ) : null}
              </strong>
              <span className="metric-foot">
                {data.speed_n
                  ? `${data.speed_n} 次输出够长的调用`
                  : "还没有输出够长的调用"}
              </span>
            </div>
            <div className="model-metric">
              <span className="metric-label">整轮耗时</span>
              <strong className="metric-value">
                {fmtDuration(data.duration_p50)}{" "}
                <small>p90 {fmtDuration(data.duration_p90)}</small>
              </strong>
              <span className="metric-foot">只算正常收尾的 {data.ok} 次</span>
            </div>
            <div className="model-metric">
              <span className="metric-label">推理占比</span>
              <strong className="metric-value">
                {fmtShare(data.reasoning_share)}
              </strong>
              <span className="metric-foot">
                {data.reasoning_share === null
                  ? "还没有可判断的输出"
                  : data.reasoning_basis === "tokens"
                    ? "按渠道回传的推理 token"
                    : "按流式推理字数估算"}
              </span>
            </div>
            <div className="model-metric">
              <span className="metric-label">未完成</span>
              <strong className="metric-value">
                {unfinished} <small>次</small>
              </strong>
              <span className="metric-foot">
                {unfinished
                  ? [
                      data.stopped ? `${data.stopped} 停止` : "",
                      data.failed ? `${data.failed} 失败` : "",
                      data.rejected ? `${data.rejected} 拒收` : "",
                    ]
                      .filter(Boolean)
                      .join(" · ")
                  : "这段时间的调用全部正常收尾"}
              </span>
            </div>
          </div>
          {data.failure_reasons.length ? (
            <p className="body-small muted latency-reasons">
              没能完成的原因：
              {data.failure_reasons
                .map(
                  (item) =>
                    `${reasonText(item.status, item.error)} ×${item.count}`,
                )
                .join("；")}
            </p>
          ) : null}

          <div className="binding-matrix-scroll">
            <table>
              <caption className="sr-only">按功能汇总的模型响应速度</caption>
              <thead>
                <tr>
                  <th scope="col">功能</th>
                  <th scope="col" className="latency-num">
                    调用
                  </th>
                  <th scope="col">正文首字</th>
                  <th scope="col">出字速度</th>
                  <th scope="col">推理占比</th>
                  <th scope="col">整轮耗时</th>
                  <th scope="col">推理档</th>
                  <th scope="col">未完成</th>
                </tr>
              </thead>
              <tbody>
                {data.features.map((item) => (
                  <LatencyFeatureRows
                    key={`${item.purpose}:${item.feature}`}
                    item={item}
                  />
                ))}
              </tbody>
            </table>
          </div>

          {data.slowest.length ? (
            <>
              <div className="section-heading latency-subheading">
                <div>
                  <h3>等得最久的几次</h3>
                  <p className="latency-subtitle">
                    流式看到第一段正文、非流式整份返回，各是多久
                  </p>
                </div>
              </div>
              <div className="binding-matrix-scroll">
                <table>
                  <caption className="sr-only">等待最久的模型调用</caption>
                  <thead>
                    <tr>
                      <th scope="col">时间</th>
                      <th scope="col">功能</th>
                      <th scope="col">模型</th>
                      <th scope="col">等待</th>
                      <th scope="col">整轮</th>
                      <th scope="col">输出</th>
                      <th scope="col">结局</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.slowest.map((call, index) => (
                      <tr key={`${call.at}:${index}`}>
                        <td data-label="时间">{fmtClock(call.at)}</td>
                        <td data-label="功能">
                          <strong>{call.label}</strong>
                        </td>
                        <td data-label="模型">{call.model || "—"}</td>
                        <td
                          data-label="等待"
                          title={
                            call.first_token_ms !== null
                              ? `首 token ${fmtDuration(call.first_token_ms)}`
                              : undefined
                          }
                        >
                          {fmtDuration(call.wait_ms)}
                        </td>
                        <td data-label="整轮">
                          {fmtDuration(call.duration_ms)}
                        </td>
                        <td data-label="输出">
                          {call.completion_tokens !== null
                            ? `${call.completion_tokens} tok`
                            : call.output_chars !== null
                              ? `${call.output_chars} 字`
                              : "—"}
                          {call.reasoning_tokens
                            ? `（推理 ${call.reasoning_tokens}）`
                            : ""}
                        </td>
                        <td data-label="结局">
                          {call.status === "ok" || call.status === "stopped"
                            ? (statusLabels.get(call.status) ?? call.status)
                            : reasonText(call.status, call.error)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          ) : null}

          <p className="model-footer-note">
            数据来自用量台账，只统计本实例发出的调用。首字从请求发出起算；出字速度只对输出够长（≥30
            token）的正常调用计算； 用户停止与断流的时长是半截，不进整轮分位。
          </p>
        </>
      ) : null}
    </section>
  );
}

function LatencyFeatureRows({ item }: { item: LatencyFeature }) {
  const unfinished = unfinishedText(item);
  return (
    <>
      <tr>
        <td data-label="功能">
          <strong>{item.label}</strong>
          <div className="latency-model">{item.models.join(" / ")}</div>
        </td>
        <td data-label="调用" className="latency-num">
          {item.calls}
        </td>
        <td data-label="正文首字" title={firstTextTitle(item)}>
          {item.first_text_n
            ? `${fmtDuration(item.first_text_p50)}（p90 ${fmtDuration(item.first_text_p90)}）`
            : item.ok
              ? "整份返回"
              : "—"}
        </td>
        <td data-label="出字速度">
          {item.speed_n ? fmtSpeed(item.speed_p50) : "—"}
        </td>
        <td data-label="推理占比">{fmtShare(item.reasoning_share)}</td>
        <td data-label="整轮耗时">{fmtDuration(item.duration_p50)}</td>
        <td data-label="推理档">
          {item.levels.map((level) => level.label).join(" / ") || "—"}
        </td>
        <td data-label="未完成">{unfinished || "—"}</td>
      </tr>
      {item.levels.length > 1 ? (
        // 同一功能在这段时间里用过不止一档推理：分档并列，开 / 关的差别一眼可比。
        <tr className="latency-levels">
          <td colSpan={8}>
            {item.levels.map((level) => (
              <span key={level.level || "none"}>
                {level.label} ×{level.calls}：
                {level.first_text_n ? (
                  <>
                    首字 {fmtDuration(level.first_text_p50)} ·{" "}
                    {fmtSpeed(level.speed_p50)} ·{" "}
                  </>
                ) : (
                  <>整轮 {fmtDuration(level.duration_p50)} · </>
                )}
                推理 {fmtShare(level.reasoning_share)}
              </span>
            ))}
          </td>
        </tr>
      ) : null}
    </>
  );
}
