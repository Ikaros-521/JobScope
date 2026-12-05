import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";

// 浮窗定位：传送门 + 固定定位，跟随触发元素并夹在视口内。
//
// 为什么不就地绝对定位：对话区嵌在 overflow:hidden 的面板里（岗位侧栏等窄面板），浮在输入框
// 上方的浮窗会被面板边缘裁掉。渲染到 body 下、按触发元素的视口坐标定位，任何宿主下都完整。
// 浮窗默认在触发元素上方，上方放不下翻到下方。
const MARGIN = 8;

export function useAnchoredPopover(open: boolean, onClose: () => void) {
  const triggerRef = useRef<HTMLElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;
  const [style, setStyle] = useState<CSSProperties>({ visibility: "hidden" });

  const place = useCallback(() => {
    const trigger = triggerRef.current;
    const popover = popoverRef.current;
    if (!trigger || !popover) return;
    const rect = trigger.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = popover;
    const maxTop = Math.max(MARGIN, window.innerHeight - height - MARGIN);
    const above = rect.top - height - MARGIN;
    const top = above >= MARGIN ? above : Math.min(rect.bottom + MARGIN, maxTop);
    const left = Math.max(MARGIN, Math.min(rect.right - width, window.innerWidth - width - MARGIN));
    setStyle({ top, left, visibility: "visible" });
  }, []);

  useLayoutEffect(() => {
    if (!open) return;
    place();
    const popover = popoverRef.current;
    if (!popover || typeof ResizeObserver === "undefined") return;
    // 内容变高（配额到达、展开明细）后重新落位，避免顶出视口。
    const observer = new ResizeObserver(place);
    observer.observe(popover);
    return () => observer.disconnect();
  }, [open, place]);

  useEffect(() => {
    if (!open) return;
    const onDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (triggerRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      closeRef.current();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      closeRef.current();
      triggerRef.current?.focus();
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    window.addEventListener("resize", place);
    // 捕获阶段：线程区、侧栏、任何祖先滚动时都要跟着走。
    document.addEventListener("scroll", place, true);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", place, true);
    };
  }, [open, place]);

  return { triggerRef, popoverRef, style };
}
