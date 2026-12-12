import { useEffect, useRef } from "react";

// 卡片「更多」菜单（2026-12-12 易用性方案批次 7C'）：把低频动作从每张卡的操作行收进来。
// 收藏页 40 张卡、每张 8~9 个常驻控件（跟进 / 话术 / 反查 / 加入横评全挤在状态选择旁），
// 主次不分；收进来之后每卡只剩主操作（推进状态）+「更多」。
// 用原生 <details> 做**流内展开**（手风琴）：卡列表 `.job-list` 是滚动容器，任何绝对定位的
// 弹出层越过它的边界都会被裁掉（实测菜单开了但画不出来、命中落到别的元素上）；流内展开
// 零裁剪零遮挡，展开时把卡撑高、下方的卡顺次下移。点外面 / Esc / 选完一项即收起，
// 同一列表里同时只开一个。
export type CardMoreItem = {
  label: string;
  title?: string;
  danger?: boolean;
  disabled?: boolean;
  onClick: () => void;
};

export function CardMoreMenu({
  items,
  label = "更多",
}: {
  items: CardMoreItem[];
  label?: string;
}) {
  const ref = useRef<HTMLDetailsElement>(null);
  useEffect(() => {
    const root = ref.current;
    if (!root) return;
    const close = () => {
      root.open = false;
    };
    // 菜单开着时点别处收起；Esc 收起（details 原生不处理）。
    const onDocClick = (event: MouseEvent) => {
      if (!root.contains(event.target as Node)) close();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") close();
    };
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, []);
  function onSummaryClick() {
    // 同一列表里只开一个：后开的把先开的收掉，不然两个菜单互相挡。
    if (!ref.current?.open)
      document.querySelectorAll("details.card-more[open]").forEach((node) => {
        if (node !== ref.current) (node as HTMLDetailsElement).open = false;
      });
  }
  return (
    <details className="card-more" ref={ref}>
      <summary
        className="text-button"
        title="更多操作"
        onClick={onSummaryClick}
      >
        {label}
        <svg
          width="10"
          height="10"
          viewBox="0 0 24 24"
          fill="none"
          aria-hidden="true"
        >
          <path
            d="m6 9 6 6 6-6"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </summary>
      <div className="card-more-menu" role="menu">
        {items.map((item) => (
          <button
            key={item.label}
            type="button"
            role="menuitem"
            className={item.danger ? "danger-text" : ""}
            title={item.title}
            disabled={item.disabled}
            onClick={() => {
              if (ref.current) ref.current.open = false;
              item.onClick();
            }}
          >
            {item.label}
          </button>
        ))}
      </div>
    </details>
  );
}
