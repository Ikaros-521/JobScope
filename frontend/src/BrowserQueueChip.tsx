import { useEffect, useRef, useState } from "react";
import {
  cancelBrowserQueue,
  getBrowserQueue,
  type BrowserQueueItem,
  type BrowserQueueSnapshot,
} from "./api";
import { toast } from "./toast";

// 轮询节奏（毫秒）：队列空时只做发现；有作业 3 秒；面板展开 1 秒；页面不可见时不轮询。
const IDLE_MS = 15000;
const BUSY_MS = 3000;
const OPEN_MS = 1000;

function waited(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  if (total < 60) return `${total} 秒`;
  return `${Math.floor(total / 60)} 分 ${total % 60} 秒`;
}

/** 顶栏「浏览器队列」芯片（2026-12-11 易用性批次 2）。
 *
 * 项目浏览器同一时刻只执行一个作业；改造前浏览器一忙任务就被弹回、要人工重点。现在作业
 * 先排队再执行，排队必须可见、可取消——否则「转圈两小时」比「立刻弹回」更糟。
 * 队列空时整个芯片不渲染，不占顶栏位置。 */
export function BrowserQueueChip() {
  const [snapshot, setSnapshot] = useState<BrowserQueueSnapshot | null>(null);
  const [open, setOpen] = useState(false);
  const [cancelling, setCancelling] = useState("");
  const rootRef = useRef<HTMLDivElement>(null);

  const active = snapshot?.active ?? null;
  const waiting = snapshot?.waiting ?? [];
  const busy = Boolean(active) || waiting.length > 0;

  useEffect(() => {
    let stopped = false;
    let timer = 0;
    const schedule = (delay: number) => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => void tick(), delay);
    };
    async function tick() {
      if (document.visibilityState === "visible") {
        try {
          const next = await getBrowserQueue();
          if (!stopped) setSnapshot(next);
        } catch {
          // 后端还没重启到带此端点的版本、或瞬断：保留上一次快照，不弹错打扰用户。
        }
      }
      if (!stopped) schedule(busy ? (open ? OPEN_MS : BUSY_MS) : IDLE_MS);
    }
    // 切回页面立刻刷一次：后台标签页里队列早就在走了，不该等下一个节拍。
    const onVisible = () => {
      if (document.visibilityState === "visible") schedule(0);
    };
    document.addEventListener("visibilitychange", onVisible);
    schedule(0);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [busy, open]);

  // 点面板外面、按 Esc 收起。
  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  async function cancel(item: BrowserQueueItem) {
    setCancelling(item.task_id);
    try {
      await cancelBrowserQueue(item.task_id);
      toast(`已取消排队：${item.label}`);
    } catch (error) {
      // 多半是 409：点下去的那一刻它刚好轮到、已开始执行——如实转述后端的话，不算故障。
      toast((error as Error).message);
    } finally {
      setCancelling("");
      try {
        setSnapshot(await getBrowserQueue());
      } catch {
        /* 下一个轮询节拍会补上 */
      }
    }
  }

  if (!snapshot || (!active && waiting.length === 0)) return null;
  return (
    <div className="browser-queue" ref={rootRef}>
      <button
        type="button"
        className={`browser-queue-chip${snapshot.stuck ? " stuck" : ""}`}
        aria-expanded={open}
        aria-haspopup="true"
        title="项目浏览器同一时刻只执行一个作业；这里显示正在执行与排队中的作业，排队中的可以取消"
        onClick={() => setOpen((value) => !value)}
      >
        <span className="browser-queue-dot" aria-hidden="true" />
        {snapshot.stuck
          ? "浏览器无响应"
          : waiting.length > 0
            ? `浏览器排队 ${waiting.length}`
            : "浏览器使用中"}
      </button>
      {open && (
        <div
          className="browser-queue-popover"
          role="dialog"
          aria-label="浏览器队列"
        >
          <strong className="browser-queue-title">浏览器队列</strong>
          {active ? (
            <p className="browser-queue-line">
              正在执行：
              <span className="browser-queue-label">{active.label}</span>
              （已 {waited(active.seconds)}）
            </p>
          ) : (
            <p className="browser-queue-line browser-queue-idle">
              浏览器空闲。
            </p>
          )}
          {snapshot.stuck && (
            <p className="browser-queue-warning" role="alert">
              正在执行的作业已超过 30
              分钟未结束，可能已卡死。请查看项目浏览器窗口；
              长时间无进展可重启应用（排队中的任务会被标为中断）。
            </p>
          )}
          <p className="browser-queue-sub">排队中 {waiting.length}</p>
          {waiting.length === 0 ? (
            <p className="browser-queue-line browser-queue-idle">
              没有排队的作业。
            </p>
          ) : (
            <ul className="browser-queue-list">
              {waiting.map((item) => (
                <li
                  key={`${item.position}-${item.label}-${item.task_id}`}
                  className="browser-queue-item"
                >
                  <span className="browser-queue-position">
                    {item.priority ? "优先" : `第 ${item.position} 位`}
                  </span>
                  <span className="browser-queue-label">{item.label}</span>
                  <span className="browser-queue-wait">
                    已等 {waited(item.seconds)}
                  </span>
                  {item.task_id ? (
                    <button
                      type="button"
                      className="browser-queue-cancel"
                      disabled={cancelling === item.task_id}
                      onClick={() => void cancel(item)}
                    >
                      {cancelling === item.task_id ? "取消中…" : "取消排队"}
                    </button>
                  ) : null}
                </li>
              ))}
            </ul>
          )}
          <p className="browser-queue-foot">
            项目浏览器同一时刻只执行一个作业；界面上的快捷操作排在批量作业前面。
          </p>
        </div>
      )}
    </div>
  );
}
