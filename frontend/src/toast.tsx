import { useEffect, useState } from "react";
import { BACKEND_DOWN_MESSAGE, readableMessage } from "./api";

type ToastKind = "notice" | "error";
type ToastAction = { label: string; onClick: () => void };
type ToastItem = {
  id: number;
  message: string;
  kind: ToastKind;
  sticky: boolean;
  action?: ToastAction;
  durationMs?: number;
};

let items: ToastItem[] = [];
let nextId = 0;
const listeners = new Set<() => void>();
// 后端断连常驻提示（2026-12-11 批次 3）的编号；非 null 表示它正在显示。
let backendNoticeId: number | null = null;

function emit() {
  listeners.forEach((listener) => listener());
}

/** 右下角弹窗提示。sticky 为 true 时不自动消失，返回的 id 可用 dismissToast 关闭；action 附带一个动作按钮（如「去横评」）；durationMs 覆盖默认停留时长。 */
export function toast(
  message: string,
  kind: ToastKind = "notice",
  sticky = false,
  action?: ToastAction,
  durationMs?: number,
): number {
  // 提示是全站报错的收口：非字符串 / 空消息换成兜底文案，浏览器原生的英文报错按固定形状翻译
  // （各处大量 `(err as Error).message` 直接送进来，在这里统一兜住，不必逐处改）。
  if (typeof message !== "string" || !message.trim())
    message = "操作没有完成，请稍后重试。";
  else message = readableMessage(message);
  // 后端断连期间每条失败请求报的都是同一句话：常驻提示已说明情况并带重试，
  // 散碎的同句提示不再叠加（会把常驻提示挤掉，或把别的提示刷出去）。
  if (!sticky && backendNoticeId !== null && message === BACKEND_DOWN_MESSAGE)
    return backendNoticeId;
  const id = ++nextId;
  const kept = items.filter(
    (item) => !(item.message === message && item.kind === kind),
  );
  items = [...kept, { id, message, kind, sticky, action, durationMs }].slice(
    -4,
  );
  emit();
  return id;
}

export function dismissToast(id: number) {
  if (id === backendNoticeId) backendNoticeId = null;
  items = items.filter((item) => item.id !== id);
  emit();
}

/** 后端断连常驻提示：全站只保留这一条（带「重试」），重复调用不叠加。 */
export function showBackendDown(retry: () => void) {
  if (backendNoticeId !== null) return;
  backendNoticeId = toast(BACKEND_DOWN_MESSAGE, "error", true, {
    label: "重试",
    onClick: retry,
  });
}
/** 后端恢复后撤掉常驻提示。 */
export function clearBackendDown() {
  if (backendNoticeId === null) return;
  dismissToast(backendNoticeId);
}

type TaskLike = { status: string; message: string };

// 排队中被取消 / 被停止要求中止（2026-12-11 易用性批次 2）：用户自己的动作，不是故障，
// 用中性短提示，不走红的长提示。
const NEUTRAL_TASK_STATUSES = ["cancelled", "interrupted"];

/** 采集/快查未完成时的统一提示。needs_login / needs_verification 要用户去浏览器动手处理，
 *  普通短提示用户注意不到，所以这类状态用红色 20 秒长提示，且文案写明状态与后端给出的处理办法。 */
export function failedTaskToast(task: TaskLike, sourceName = ""): number {
  const labels: Record<string, string> = {
    needs_login: "需要登录",
    needs_verification: "需要人工验证",
    backoff: "浏览器正忙",
    unsupported: "本次未采集",
    failed: "采集失败",
    cancelled: "已取消",
    interrupted: "已中止",
  };
  const label = labels[task.status] || "未完成";
  const head = sourceName ? `${sourceName}${label}` : label;
  const body = task.message || "请按页面提示处理后重试";
  const long =
    task.status === "needs_login" || task.status === "needs_verification";
  const neutral = NEUTRAL_TASK_STATUSES.includes(task.status);
  return toast(
    `${head}：${body}`,
    neutral ? "notice" : "error",
    false,
    undefined,
    long ? 20000 : undefined,
  );
}

/** 任务是否已成功落库（各来源的状态别名不止一个，判断收口在这里）。 */
export function taskSucceeded(task: TaskLike): boolean {
  return task.status === "completed" || task.status === "success";
}

export function ToastHost() {
  const [snapshot, setSnapshot] = useState(items);
  useEffect(() => {
    const update = () => setSnapshot(items);
    listeners.add(update);
    return () => {
      listeners.delete(update);
    };
  }, []);
  return (
    <div className="toast-viewport" aria-live="polite">
      {snapshot.map((item) => (
        <Toast key={item.id} item={item} />
      ))}
    </div>
  );
}

function Toast({ item }: { item: ToastItem }) {
  useEffect(() => {
    if (item.sticky) return;
    // 带动作按钮的提示给足阅读时间，避免用户还没点就消失；错误提示停留更久，尤其需要登录/验证这类要用户动手的。
    const timeout =
      item.durationMs ??
      (item.kind === "error" ? 15000 : item.action ? 8000 : 4500);
    const timer = window.setTimeout(() => dismissToast(item.id), timeout);
    return () => window.clearTimeout(timer);
  }, [item]);
  return (
    <div
      className={`toast ${item.kind}`}
      role={item.kind === "error" ? "alert" : "status"}
    >
      {item.sticky && <span className="spinner" aria-hidden="true" />}
      <span>{item.message}</span>
      {item.action ? (
        <button
          type="button"
          className="toast-action"
          onClick={() => {
            const run = item.action?.onClick;
            dismissToast(item.id);
            run?.();
          }}
        >
          {item.action.label}
        </button>
      ) : null}
      <button
        type="button"
        aria-label={item.kind === "error" ? "关闭错误提示" : "关闭通知"}
        onClick={() => dismissToast(item.id)}
      >
        ×
      </button>
    </div>
  );
}
