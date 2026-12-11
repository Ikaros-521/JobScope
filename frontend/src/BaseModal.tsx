import { useEffect, useRef, type KeyboardEvent, type ReactNode } from "react";

// 统一弹窗外壳（2026-12-11 易用性批次 3）：遮罩、Esc、焦点收口到这里，各弹窗只写内容。
// 此前 10 处弹窗各写一遍遮罩点击，Esc 挂在面板的 onKeyDown 上——焦点不在面板里时按 Esc
// 没反应（主体确认框干脆没有 Esc），打开后焦点还留在背后的按钮上，Tab 会跳到遮罩底下的
// 页面去。新增弹窗一律用本组件，不要再手写 .modal-backdrop。
// 约定：
// - 打开即把焦点移进面板（已有 autoFocus 的控件优先，否则第一个可聚焦控件，再不行聚焦
//   面板本身），关闭后焦点回到打开它的那个元素；
// - Esc 与 Tab 焦点圈只认「焦点在面板内」——叠在它上面的确认框 / ⌘K 搜索各自拿焦点、
//   各自处理 Esc，不会一次按键关掉两层；
// - busy 期间 Esc 与点遮罩都不关（生成 / 保存进行中），由调用方传入；
// - 中文输入法组字中的 Esc 只取消候选框，不关弹窗。
const FOCUSABLE = [
  "a[href]",
  "button:not(:disabled)",
  "input:not(:disabled):not([type='hidden'])",
  "select:not(:disabled)",
  "textarea:not(:disabled)",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

// 焦点轨迹：最近若干个获得过焦点的元素。弹窗关闭时从这里找「打开它的那个元素」归还焦点——
// 弹窗里的 autoFocus 控件、以及叠在上面的确认框，都会在本组件的 effect 之前改写 activeElement，
// 现取会取到自己面板里的控件。只记不删，每个弹窗按自己的面板范围往外找。
const focusTrail: HTMLElement[] = [];
if (typeof document !== "undefined")
  document.addEventListener("focusin", (event) => {
    const target = event.target as HTMLElement | null;
    if (
      target &&
      target !== document.body &&
      focusTrail[focusTrail.length - 1] !== target
    ) {
      focusTrail.push(target);
      if (focusTrail.length > 12) focusTrail.shift();
    }
  });
function lastFocusOutside(panel: HTMLElement | null): HTMLElement | null {
  for (let index = focusTrail.length - 1; index >= 0; index -= 1) {
    const element = focusTrail[index];
    if (
      element !== panel &&
      !(panel && panel.contains(element)) &&
      element.isConnected
    )
      return element;
  }
  return null;
}

export function BaseModal({
  className = "",
  labelledBy,
  label,
  onClose,
  busy = false,
  children,
}: {
  /** 面板上的附加类名（如 outreach-editor、confirm-modal），决定宽度与内部版式 */
  className?: string;
  labelledBy?: string;
  /** 没有标题元素可引用时给一句无障碍名称 */
  label?: string;
  onClose: () => void;
  busy?: boolean;
  children: ReactNode;
}) {
  const panel = useRef<HTMLElement | null>(null);
  // 事件回调里读最新的一份（渲染期镜像；只在事件里读，不在同一事件的 setState 之后读）
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const busyRef = useRef(busy);
  busyRef.current = busy;

  useEffect(() => {
    const node = panel.current;
    // 面板里带 autoFocus 的控件会在本 effect 之前就抢走焦点，所以「打开它的元素」不能在这里
    // 现取 activeElement——从焦点轨迹里找最近一个不在本面板内的元素。
    const active = document.activeElement as HTMLElement | null;
    const opener =
      active && node && !node.contains(active) && active !== document.body
        ? active
        : lastFocusOutside(node);
    if (node && !node.contains(document.activeElement)) {
      const first = node.querySelector<HTMLElement>(FOCUSABLE);
      (first ?? node).focus();
    }
    return () => {
      // 焦点归还：打开它的元素还在页面上才还（列表刷新后原按钮可能已经不在了）
      if (opener) opener.focus();
    };
  }, []);

  function onKeyDown(event: KeyboardEvent<HTMLElement>) {
    if (event.key === "Escape" && !event.nativeEvent.isComposing) {
      event.stopPropagation();
      if (!busyRef.current) closeRef.current();
      return;
    }
    if (event.key !== "Tab") return;
    // 焦点圈：Tab 在面板内循环，不出到遮罩底下的页面
    const focusable = Array.from(
      event.currentTarget.querySelectorAll<HTMLElement>(FOCUSABLE),
    ).filter((element) => element.getClientRects().length > 0);
    if (!focusable.length) {
      event.preventDefault();
      event.currentTarget.focus();
      return;
    }
    const first = focusable[0];
    const last = focusable[focusable.length - 1];
    const current = document.activeElement;
    if (
      event.shiftKey &&
      (current === first || current === event.currentTarget)
    ) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && current === last) {
      event.preventDefault();
      first.focus();
    } else if (!event.currentTarget.contains(current)) {
      event.preventDefault();
      first.focus();
    }
  }

  return (
    <div
      className="modal-backdrop"
      onMouseDown={(event) => {
        if (event.target !== event.currentTarget) return;
        // busy 时不关；点遮罩会把焦点甩回 body，顺手拉回面板，Esc 才继续有效
        if (busyRef.current) panel.current?.focus();
        else closeRef.current();
      }}
    >
      <section
        ref={panel}
        tabIndex={-1}
        className={`modal paper-panel${className ? ` ${className}` : ""}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy}
        aria-label={labelledBy ? undefined : label}
        onKeyDown={onKeyDown}
      >
        {children}
      </section>
    </div>
  );
}
