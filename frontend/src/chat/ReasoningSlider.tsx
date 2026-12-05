import { useCallback, useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent } from "react";
import { createPortal } from "react-dom";
import { isOrchestrator, nearestTier, starField, tierPosition } from "./optics";
import type { ReasoningLevel } from "./optics";
import { useAnchoredPopover } from "./useAnchoredPopover";

// 推理滑块：模型菜单旁选本会话的推理档位。
//
// 视觉语言借鉴 Obsidian Prism 的「星辰滑块 / Orchestrator 切工水晶」：常规模型是随档位点亮星尘的
// 轨道，Orchestrator 类模型换成一条切面水晶。净室重写（SVG + CSS，无 WebGL、无新依赖）。
// 轨道只在浮窗里渲染——工具条上的触发按钮是纯静态的，空闲零动画。

type Props = {
  levels: ReasoningLevel[];
  // ''=跟随渠道默认；非空=本会话显式选定的档位键。
  value: string;
  defaultLevel: string;
  model: string;
  onChange: (level: string) => void;
  disabled?: boolean;
};

const STAR_DOTS = starField(22);

// 轨道的指针 / 键盘交互，两种皮肤共用。按最近档位吸附；只有一档时恒为第 0 档。
function useTierPointer(count: number, index: number, onPick: (next: number) => void) {
  const trackRef = useRef<HTMLDivElement | null>(null);
  const picking = useRef(false);
  const pick = (clientX: number) => {
    const rect = trackRef.current?.getBoundingClientRect();
    if (!rect || rect.width <= 0) return;
    onPick(nearestTier((clientX - rect.left) / rect.width, count));
  };
  return {
    trackRef,
    onPointerDown: (event: PointerEvent<HTMLDivElement>) => {
      // 不抢走触发按钮的焦点：拖动只是选档，Esc 仍能关浮窗并回到触发按钮。
      event.preventDefault();
      event.currentTarget.setPointerCapture(event.pointerId);
      picking.current = true;
      pick(event.clientX);
    },
    onPointerMove: (event: PointerEvent<HTMLDivElement>) => {
      if (picking.current) pick(event.clientX);
    },
    onPointerUp: () => {
      picking.current = false;
    },
    onKeyDown: (event: KeyboardEvent<HTMLDivElement>) => {
      let next: number | null = null;
      if (event.key === "ArrowRight" || event.key === "ArrowUp")
        next = Math.min(count - 1, index + 1);
      else if (event.key === "ArrowLeft" || event.key === "ArrowDown")
        next = Math.max(0, index - 1);
      else if (event.key === "Home") next = 0;
      else if (event.key === "End") next = count - 1;
      if (next === null) return;
      event.preventDefault();
      onPick(next);
    },
  };
}

function Sparkle({ className }: { className: string }) {
  return (
    <svg className={className} width="10" height="10" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <path
        d="M8 0C8.6 4.8 11.2 7.4 16 8C11.2 8.6 8.6 11.2 8 16C7.4 11.2 4.8 8.6 0 8C4.8 7.4 7.4 4.8 8 0Z"
        fill="currentColor"
      />
    </svg>
  );
}

function StarTrack({
  levels,
  index,
  pointer,
}: {
  levels: ReasoningLevel[];
  index: number;
  pointer: ReturnType<typeof useTierPointer>;
}) {
  const count = levels.length;
  const position = tierPosition(index, count);
  // 星尘随档位渐亮：最低档是熄着的，越往上越亮。
  const energy = count > 1 ? index / (count - 1) : 0;
  return (
    <div
      ref={pointer.trackRef}
      className={`reason-track stars${energy > 0 ? " energized" : ""}`}
      role="slider"
      tabIndex={0}
      aria-label="推理等级"
      aria-valuemin={0}
      aria-valuemax={count - 1}
      aria-valuenow={index}
      aria-valuetext={levels[index]?.label}
      onPointerDown={pointer.onPointerDown}
      onPointerMove={pointer.onPointerMove}
      onPointerUp={pointer.onPointerUp}
      onPointerCancel={pointer.onPointerUp}
      onKeyDown={pointer.onKeyDown}
    >
      <span className="reason-track-base" aria-hidden="true" />
      <span className="reason-fill" style={{ width: `${position}%` }} aria-hidden="true" />
      <span
        className="reason-energy"
        style={{ width: `${position}%`, opacity: energy }}
        aria-hidden="true"
      >
        {STAR_DOTS.map((dot, order) => (
          <span
            key={order}
            className="reason-star"
            style={{
              left: `${dot.x}%`,
              top: `${dot.y}%`,
              width: dot.size,
              height: dot.size,
              animationDelay: `${dot.delay}s`,
              animationDuration: `${dot.duration}s`,
            }}
          />
        ))}
      </span>
      <span className="reason-ticks" aria-hidden="true">
        {levels.map((level, order) => (
          <span
            key={level.key}
            className={`reason-tick${order <= index ? " is-on" : ""}`}
            style={{ left: `${tierPosition(order, count)}%` }}
          />
        ))}
      </span>
      <span className="reason-knob" style={{ left: `${position}%` }} aria-hidden="true" />
    </div>
  );
}

// 切工水晶：一条由斜切面拼成的水晶条，已到达的档位点亮切面。
const CRYSTAL_WIDTH = 360;
const CRYSTAL_HEIGHT = 36;

function CrystalTrack({
  levels,
  index,
  pointer,
}: {
  levels: ReasoningLevel[];
  index: number;
  pointer: ReturnType<typeof useTierPointer>;
}) {
  const count = levels.length;
  const position = tierPosition(index, count);
  const slice = CRYSTAL_WIDTH / Math.max(1, count);
  const mid = CRYSTAL_HEIGHT / 2 + 2;
  const slant = 9;
  return (
    <div
      ref={pointer.trackRef}
      className="reason-track crystal"
      role="slider"
      tabIndex={0}
      aria-label="推理等级"
      aria-valuemin={0}
      aria-valuemax={count - 1}
      aria-valuenow={index}
      aria-valuetext={levels[index]?.label}
      onPointerDown={pointer.onPointerDown}
      onPointerMove={pointer.onPointerMove}
      onPointerUp={pointer.onPointerUp}
      onPointerCancel={pointer.onPointerUp}
      onKeyDown={pointer.onKeyDown}
    >
      <svg
        className="crystal-svg"
        viewBox={`0 0 ${CRYSTAL_WIDTH} ${CRYSTAL_HEIGHT}`}
        preserveAspectRatio="none"
        aria-hidden="true"
        focusable="false"
      >
        <defs>
          <linearGradient id="crystal-lit" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#ffffff" />
            <stop offset="0.45" stopColor="#dbe6f2" />
            <stop offset="0.5" stopColor="#8fa6c4" />
            <stop offset="1" stopColor="#c5d3e4" />
          </linearGradient>
          <linearGradient id="crystal-dim" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0" stopColor="#eef1f2" />
            <stop offset="0.5" stopColor="#d5dbdc" />
            <stop offset="1" stopColor="#e5e9e9" />
          </linearGradient>
          <linearGradient id="crystal-sheen" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0" stopColor="#ffffff" stopOpacity="0" />
            <stop offset="0.5" stopColor="#ffffff" stopOpacity="0.75" />
            <stop offset="1" stopColor="#ffffff" stopOpacity="0" />
          </linearGradient>
          <clipPath id="crystal-clip">
            <rect x="0" y="0" width={CRYSTAL_WIDTH} height={CRYSTAL_HEIGHT} rx="18" />
          </clipPath>
        </defs>
        <g clipPath="url(#crystal-clip)">
          {levels.map((level, order) => {
            const x0 = order * slice;
            const x1 = x0 + slice + slant;
            const lit = order <= index;
            return (
              <g key={level.key} className={lit ? "crystal-facet is-lit" : "crystal-facet"}>
                {/* 上半切面向右倾、下半向左倾，中间棱线错位，形成「切工」的折光感。 */}
                <polygon
                  points={`${x0 + slant},0 ${x1 + slant},0 ${x1},${mid} ${x0},${mid}`}
                  fill={lit ? "url(#crystal-lit)" : "url(#crystal-dim)"}
                />
                <polygon
                  points={`${x0},${mid} ${x1},${mid} ${x1 - slant},${CRYSTAL_HEIGHT} ${x0 - slant},${CRYSTAL_HEIGHT}`}
                  fill={lit ? "url(#crystal-lit)" : "url(#crystal-dim)"}
                />
                <polyline
                  points={`${x0 + slant},0 ${x0},${mid} ${x0 - slant},${CRYSTAL_HEIGHT}`}
                  className="crystal-edge"
                />
              </g>
            );
          })}
          <rect className="crystal-sheen" y="3" width="120" height="8" rx="4" fill="url(#crystal-sheen)" />
        </g>
        <rect
          className="crystal-rim"
          x="0.5"
          y="0.5"
          width={CRYSTAL_WIDTH - 1}
          height={CRYSTAL_HEIGHT - 1}
          rx="17.5"
        />
        {/* 当前档位的水晶标：菱形，落在档位刻度上。 */}
        <g className="crystal-marker" transform={`translate(${(position / 100) * CRYSTAL_WIDTH} ${CRYSTAL_HEIGHT / 2})`}>
          <path d="M0 -8 L6.5 0 L0 8 L-6.5 0 Z" className="crystal-marker-body" />
          <path d="M0 -4 L3.2 0 L0 4 L-3.2 0 Z" className="crystal-marker-core" />
        </g>
      </svg>
    </div>
  );
}

export function ReasoningControl({
  levels,
  value,
  defaultLevel,
  model,
  onChange,
  disabled = false,
}: Props) {
  const [open, setOpen] = useState(false);
  const close = useCallback(() => setOpen(false), []);
  const { triggerRef, popoverRef, style } = useAnchoredPopover(open, close);
  const count = levels.length;
  // ''=跟随渠道默认：显示与交互都落在渠道默认档上，另加「默认」标记。
  const activeKey = levels.some((level) => level.key === value) ? value : defaultLevel;
  const activeIndex = Math.max(
    0,
    levels.findIndex((level) => level.key === activeKey),
  );
  const active = levels[activeIndex];
  const pick = useCallback(
    (next: number) => {
      const level = levels[next];
      if (level && level.key !== value) onChange(level.key);
    },
    [levels, value, onChange],
  );
  const pointer = useTierPointer(count, activeIndex, pick);
  const crystal = isOrchestrator(model);
  if (!active) return null;
  const label = `推理 ${active.label}${value ? "" : "（渠道默认）"}`;
  return (
    <div className="reasoning-group">
      <button
        ref={(node) => {
          triggerRef.current = node;
        }}
        type="button"
        className={`reasoning-trigger${crystal ? " is-crystal" : ""}${value ? "" : " is-default"}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={`${label}，点击调整推理等级`}
        title={`${label} · 点击调整`}
        disabled={disabled}
        onClick={() => setOpen((current) => !current)}
      >
        {crystal ? (
          <span className="reasoning-trigger-crystal" aria-hidden="true" />
        ) : (
          <span className="reasoning-trigger-stars" aria-hidden="true">
            {levels.map((level, order) => (
              <Sparkle
                key={level.key}
                className={`reasoning-spark${order <= activeIndex ? " is-lit" : ""}`}
              />
            ))}
          </span>
        )}
        <span className="reasoning-trigger-label">{active.label}</span>
      </button>
      {open &&
        createPortal(
          <div
            ref={popoverRef}
            className="optics-popover reasoning-popover"
            style={style}
            role="dialog"
            aria-label="推理等级"
          >
            <header className="reasoning-head">
              <span className="reasoning-title">
                推理等级
                {crystal && <em> · Orchestrator</em>}
              </span>
              <span key={active.key} className="reasoning-value is-glowing">
                {active.label}
                {value ? "" : <i>默认</i>}
              </span>
            </header>
            <div className="reasoning-track-wrap">
              {crystal ? (
                <CrystalTrack levels={levels} index={activeIndex} pointer={pointer} />
              ) : (
                <StarTrack levels={levels} index={activeIndex} pointer={pointer} />
              )}
            </div>
            {/* 刻度名即档位按钮：不必拖动也能点选，键盘与读屏走同一条路。 */}
            <div className="reasoning-scale" role="group" aria-label="档位">
              {levels.map((level, order) => (
                <button
                  key={level.key}
                  type="button"
                  className={`reasoning-step${order === activeIndex ? " is-active" : ""}`}
                  aria-pressed={order === activeIndex}
                  onClick={() => pick(order)}
                >
                  {level.label}
                </button>
              ))}
            </div>
            <p className="reasoning-note">
              本会话生效，下一次发送起按所选档位请求
              {value ? "" : "；当前跟随渠道默认"}
              {value ? (
                <>
                  {" · "}
                  <button
                    type="button"
                    className="reasoning-reset"
                    onClick={() => onChange("")}
                  >
                    改回渠道默认
                  </button>
                </>
              ) : null}
              。档位在「模型设置 → 渠道」里配置。
            </p>
          </div>,
          document.body,
        )}
    </div>
  );
}
