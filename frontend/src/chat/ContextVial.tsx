import { useCallback, useEffect, useId, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { getUsageQuota } from "../api";
import {
  QUOTA_STATUS_LABEL,
  QUOTA_UNIT_LABEL,
  formatDuration,
  tokensLabel,
  vialTone,
} from "./optics";
import type { ContextSlice, QuotaSnapshot, QuotaWindow } from "./optics";
import { useAnchoredPopover } from "./useAnchoredPopover";

// 上下文试管：输入框旁的小玻璃管实时显示上下文用量，点开是用量浮窗——
// 上下文按片拆开看（系统提示 / 摘要 / 历史 / 当前输入），再看 5 小时与周度配额还剩多少。
//
// 视觉语言借鉴 Obsidian Prism 的「512K 浅水试管」，实现是净室重写：SVG 玻璃管 + 液面，
// 液位变化走 CSS 过渡，气泡只在生成期间动（空闲零重绘），不引入 WebGL 与任何新依赖。

type Props = {
  // null=服务端基数尚未取到，显示「—」。
  tokens: number | null;
  windowTokens: number;
  // true=生成中，取的是模型回传的真实用量；false=空闲时的首轮输入预估。
  measured: boolean;
  slices?: ContextSlice[];
  channelId?: string;
  running?: boolean;
  disabled?: boolean;
};

const SLICE_COLORS = ["#1f8fb0", "#5470c6", "#91cc75", "#fac858", "#ee6666", "#9a60b4"];
const SLICE_COLOR_REST = "#a9b2ae";
const REFRESH_MS = 30000;

// 气泡：自液面下方升起、到液面淡出。位置写死，渲染结果稳定。
const BUBBLES = [
  { x: 0.3, y: 0.25, r: 0.09, delay: 0, duration: 2.4 },
  { x: 0.62, y: 0.5, r: 0.06, delay: 0.9, duration: 3.1 },
  { x: 0.45, y: 0.78, r: 0.07, delay: 1.7, duration: 2.8 },
];

function VialGlyph({
  percent,
  tone,
  streaming,
  large = false,
}: {
  percent: number;
  tone: string;
  streaming: boolean;
  large?: boolean;
}) {
  const id = useId();
  const width = large ? 44 : 14;
  const height = large ? 150 : 24;
  const radius = large ? 13 : 6;
  const inner = height - 2;
  // 液体块与内管同高、液面在块顶；整块下移「空出来的高度」，裁剪后就是自下而上的液位。
  const shift = (1 - percent / 100) * (inner - 3);
  const liquidDepth = large ? 110 : 16;
  return (
    <svg
      className={`vial-glyph ${tone}${streaming ? " streaming" : ""}`}
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      aria-hidden="true"
      focusable="false"
    >
      <defs>
        <linearGradient id={`${id}-liquid`} x1="0" y1="0" x2="1" y2="0">
          <stop offset="0" className="vial-stop-edge" />
          <stop offset="0.55" className="vial-stop-core" />
          <stop offset="1" className="vial-stop-edge" />
        </linearGradient>
        <clipPath id={`${id}-tube`}>
          <rect x="1" y="1" width={width - 2} height={inner} rx={radius - 1} />
        </clipPath>
      </defs>
      <g clipPath={`url(#${id}-tube)`}>
        <g
          className="vial-liquid-group"
          style={{ transform: `translateY(${shift}px)` }}
        >
          <rect x="1" y="0" width={width - 2} height={height} fill={`url(#${id}-liquid)`} />
          <ellipse
            className="vial-meniscus"
            cx={width / 2}
            cy="0.5"
            rx={(width - 2) / 2}
            ry={large ? 4 : 1.6}
          />
          {streaming &&
            BUBBLES.map((bubble, index) => (
              <circle
                key={index}
                className="vial-bubble"
                cx={2 + bubble.x * (width - 4)}
                cy={3 + bubble.y * liquidDepth}
                r={Math.max(0.8, bubble.r * width)}
                style={{
                  animationDelay: `-${bubble.delay}s`,
                  animationDuration: `${bubble.duration}s`,
                }}
              />
            ))}
        </g>
      </g>
      <rect
        className="vial-glass"
        x="0.5"
        y="0.5"
        width={width - 1}
        height={height - 1}
        rx={radius}
      />
      <rect
        className="vial-shine"
        x={large ? 5 : 2.6}
        y={large ? 12 : 4}
        width={large ? 3 : 1.2}
        height={large ? 118 : 14}
        rx={1}
      />
    </svg>
  );
}

function QuotaRow({
  name,
  window,
  serverTime,
}: {
  name: string;
  window: QuotaWindow | null;
  // 服务端签发快照的时刻（ISO）。倒计时一律用相对时长，不受两端时钟偏差影响。
  serverTime: string;
}) {
  if (!window) {
    return (
      <div className="quota-row is-unset">
        <span className="quota-name">{name}</span>
        <span className="quota-meta">未配置限额</span>
      </div>
    );
  }
  const unit = QUOTA_UNIT_LABEL[window.unit];
  const usedFraction = window.limit > 0 ? Math.min(1, window.used / window.limit) : 0;
  const issuedAt = Date.parse(serverTime);
  const elapsed = Number.isNaN(issuedAt) ? 0 : (Date.now() - issuedAt) / 1000;
  const resetIn = window.reset_in === null ? null : window.reset_in - elapsed;
  // 耗尽时刻是绝对戳：先换成「距签发时刻」的相对时长，再随本地时间流逝。
  const exhaustIn =
    window.exhaust_at && !Number.isNaN(issuedAt)
      ? (Date.parse(window.exhaust_at) - issuedAt) / 1000 - elapsed
      : null;
  let meta: string;
  if (window.status === "idle") meta = "窗口未开启 · 下一次调用起算";
  else if (resetIn === null) meta = "重置时间暂不可得";
  else {
    meta = `${formatDuration(resetIn)}后重置`;
    if (window.status === "tight" && exhaustIn !== null)
      meta += ` · 照当前节奏约 ${formatDuration(exhaustIn)}后耗尽`;
  }
  if (window.unit === "tokens" && window.unmeasured > 0)
    meta += ` · ${window.unmeasured} 次未回传用量未计入`;
  return (
    <div className={`quota-row is-${window.status}`}>
      <div className="quota-row-head">
        <span className="quota-name">{name}</span>
        <span className="quota-remaining">
          剩余 {window.remaining} / {window.limit} {unit}
        </span>
      </div>
      <div
        className="quota-bar"
        role="progressbar"
        aria-label={`${name}已用`}
        aria-valuemin={0}
        aria-valuemax={window.limit}
        aria-valuenow={window.used}
        aria-valuetext={`已用 ${window.used}，剩余 ${window.remaining} / ${window.limit} ${unit}`}
      >
        <span className="quota-bar-fill" style={{ width: `${usedFraction * 100}%` }} />
      </div>
      <div className="quota-row-foot">
        <span className={`quota-status is-${window.status}`}>
          {QUOTA_STATUS_LABEL[window.status]}
        </span>
        <span className="quota-meta">{meta}</span>
      </div>
    </div>
  );
}

function UsageDetail({
  tokens,
  windowTokens,
  measured,
  slices,
  channelId,
}: {
  tokens: number | null;
  windowTokens: number;
  measured: boolean;
  slices: ContextSlice[];
  channelId: string;
}) {
  const [quota, setQuota] = useState<QuotaSnapshot | null>(null);
  const [quotaError, setQuotaError] = useState("");
  // 打开才拉、每 30 秒续拉一次：结算要读台账，不挂在对话区的常规加载路径上。
  useEffect(() => {
    let cancelled = false;
    const load = () => {
      getUsageQuota()
        .then((snapshot) => {
          if (cancelled) return;
          setQuota(snapshot);
          setQuotaError("");
        })
        .catch((err: Error) => {
          if (!cancelled) setQuotaError(err.message || "配额余量暂不可得");
        });
    };
    load();
    const timer = window.setInterval(load, REFRESH_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  const rows = useMemo(() => {
    const list = slices.filter((slice) => slice.tokens > 0);
    if (!measured || tokens === null) return list;
    // 实测总量里对不上的那部分（工具结果、多轮累积）单独成片，不让切片之和冒充总量。
    const rest = tokens - list.reduce((sum, slice) => sum + slice.tokens, 0);
    return rest > 0
      ? [
          ...list,
          {
            key: "rest",
            label: "其余（工具结果与多轮累积）",
            tokens: rest,
            note: "实测总量减去估算切片",
          },
        ]
      : list;
  }, [slices, measured, tokens]);
  const base =
    tokens !== null && tokens > 0
      ? tokens
      : rows.reduce((sum, slice) => sum + slice.tokens, 0) || 1;
  const percent =
    windowTokens > 0 && tokens !== null
      ? Math.min(100, (tokens / windowTokens) * 100)
      : 0;
  const tone = vialTone(percent);

  return (
    <>
      <header className="usage-head">
        <div>
          <h3 className="usage-title">上下文用量</h3>
          <p className="usage-sub">
            {tokensLabel(windowTokens)} 窗口 · {measured ? "实测" : "预估"}
          </p>
        </div>
        <span className={`usage-percent is-${tone}`}>{Math.round(percent)}%</span>
      </header>
      <div className="usage-context">
        <div className="usage-vial">
          <VialGlyph percent={percent} tone={tone} streaming={false} large />
          <div className="usage-vial-ticks" aria-hidden="true">
            {[75, 50, 25].map((mark) => (
              <span key={mark} style={{ top: `${mark}%` }}>
                {tokensLabel(windowTokens * (1 - mark / 100))}
              </span>
            ))}
          </div>
        </div>
        <ul className="usage-slices">
          {rows.length === 0 && <li className="usage-empty">暂无切片数据</li>}
          {rows.map((slice, index) => (
            <li
              key={slice.key}
              className="usage-slice"
              title={slice.note || undefined}
            >
              <span className="usage-slice-label">{slice.label}</span>
              <span className="usage-slice-tokens">{tokensLabel(slice.tokens)}</span>
              <span className="usage-slice-bar" aria-hidden="true">
                <span
                  style={{
                    width: `${Math.min(100, (slice.tokens / base) * 100)}%`,
                    background:
                      slice.key === "rest"
                        ? SLICE_COLOR_REST
                        : SLICE_COLORS[index % SLICE_COLORS.length],
                  }}
                />
              </span>
            </li>
          ))}
        </ul>
      </div>
      <p className="usage-note">
        {measured
          ? "总量取模型回传的实际输入；切片按字符折算估算，只表示大致构成。"
          : "全部为按字符折算的估算值，以模型实际回传为准。"}
      </p>
      <section className="usage-quota">
        <h4 className="usage-section-title">
          配额余量 <span>5 小时 / 周度</span>
        </h4>
        {quotaError && <p className="usage-empty">{quotaError}</p>}
        {!quotaError && !quota && <p className="usage-empty">正在读取用量台账…</p>}
        {quota &&
          (quota.channels.length === 0 ? (
            <p className="usage-empty">
              还没有渠道配置配额。到「模型设置 → 渠道」填写套餐的 5 小时 / 每周限额后，这里会显示余量。
            </p>
          ) : (
            quota.channels.map((channel) => (
              <div
                key={channel.channel_id}
                className={`usage-quota-channel${
                  channel.channel_id === channelId ? " is-current" : ""
                }`}
              >
                <div className="usage-quota-head">
                  <span className="usage-quota-name">{channel.name}</span>
                  {channel.channel_id === channelId && (
                    <span className="usage-quota-current">当前渠道</span>
                  )}
                </div>
                <QuotaRow
                  name="5 小时"
                  window={channel.five_hour}
                  serverTime={quota.server_time}
                />
                <QuotaRow
                  name="本周"
                  window={channel.weekly}
                  serverTime={quota.server_time}
                />
              </div>
            ))
          ))}
      </section>
      <p className="usage-note">
        余量 = 渠道限额 − 本实例发出的调用，其他客户端的用量不计入；窗口自首条调用起算，到期整窗重置。
      </p>
    </>
  );
}

export function ContextVial({
  tokens,
  windowTokens,
  measured,
  slices = [],
  channelId = "",
  running = false,
  disabled = false,
}: Props) {
  const [open, setOpen] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  const { triggerRef, popoverRef, style } = useAnchoredPopover(open, close);
  const percent =
    windowTokens > 0 && tokens !== null
      ? Math.min(100, (tokens / windowTokens) * 100)
      : 0;
  const tone = vialTone(percent);
  const summary =
    tokens === null
      ? "上下文用量暂不可用"
      : `${measured ? "实际" : "预估"} ${tokensLabel(tokens)} / ${tokensLabel(windowTokens)}`;
  const detail = `${summary} tokens（${Math.round(percent)}%）。点击查看上下文切片与配额余量`;
  return (
    <div className="context-vial-group">
      <button
        ref={(node) => {
          triggerRef.current = node;
        }}
        type="button"
        className={`context-vial ${tone}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={detail}
        title={detail}
        disabled={disabled}
        onClick={() => setOpen((current) => !current)}
      >
        <VialGlyph percent={percent} tone={tone} streaming={running} />
        <span className="context-vial-text" aria-hidden="true">
          {tokens === null ? "—" : summary}
        </span>
      </button>
      {open &&
        createPortal(
          <div
            ref={popoverRef}
            className="optics-popover usage-popover"
            style={style}
            role="dialog"
            aria-label="上下文用量明细"
          >
            <UsageDetail
              tokens={tokens}
              windowTokens={windowTokens}
              measured={measured}
              slices={slices}
              channelId={channelId}
            />
          </div>,
          document.body,
        )}
    </div>
  );
}
