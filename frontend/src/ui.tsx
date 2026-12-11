import type { ReactNode } from "react";
import { BACKEND_DOWN_MESSAGE, checkBackend, safeUrl } from "./api";
import { useBackendReachable } from "./backendStatus";
import { Icon } from "./Icon";

// App 与各视图共享的最小组件面（2026-11-17 自 App.tsx 拆出）：纯展示原子，无请求。
// 任务/来源状态的中文表随 Badge 搬来；新增视图直接从这里取，不要在 App 里再长副本。
// 唯一例外是 Empty 订阅后端可达性（2026-12-11 批次 3）：后端连不上时不许说「还没有」。

export const statusNames: Record<string, string> = {
  completed: "已完成",
  success: "已完成",
  running: "采集中",
  pending: "等待中",
  cancelled: "已停止",
  failed: "失败",
  needs_login: "需要登录",
  needing_login: "需要登录",
  login_required: "需要登录",
  needs_verification: "需要验证",
  verification_required: "需要验证",
  requires_verification: "需要验证",
  unsupported: "暂不支持",
  available: "可用",
  ready: "可用",
  not_configured: "未配置",
  blocked: "访问受限",
  backoff: "退避等待",
  opt_in: "需你自行开启",
  skipped: "已跳过",
  degraded: "已降级留档",
};

export function Button({
  children,
  busy,
  ...props
}: React.ButtonHTMLAttributes<HTMLButtonElement> & { busy?: boolean }) {
  return (
    <button {...props} disabled={props.disabled || busy}>
      {busy ? <span className="spinner" /> : null}
      {children}
    </button>
  );
}
// 加载失败态（2026-12-11 易用性批次 3）：四态（加载 / 空 / 错误 / 就绪）里的「错误」。
// 此前多数视图读失败后落到空列表，显示成「还没有数据」——那是谎报；这里明确说
// 「没能加载出来」并给重试。message 用 errorMessage(err) 取；onRetry 缺省只提示不重试。
// compact 给窄侧栏用（原来是一条小字空态的位置），整块版式给主内容区用。
export function LoadError({
  title = "没能加载出来",
  message,
  onRetry,
  compact = false,
}: {
  /** 默认「没能加载出来」；有更具体的说法时传入（如「暂时无法读取模型配置」） */
  title?: string;
  message: string;
  onRetry?: () => void;
  compact?: boolean;
}) {
  if (compact)
    return (
      <p className="load-error-compact" role="alert">
        {title}：{message}{" "}
        {onRetry ? (
          <button
            type="button"
            className="text-button"
            onClick={onRetry}
            aria-label="重试加载"
          >
            重试
          </button>
        ) : null}
      </p>
    );
  return (
    <div className="empty load-error" role="alert">
      <div className="empty-icon">
        <Icon name="alert" />
      </div>
      <h3>{title}</h3>
      <p>{message}</p>
      {onRetry ? (
        <div className="today-empty-actions">
          <button type="button" className="button primary" onClick={onRetry}>
            重试
          </button>
        </div>
      ) : null}
    </div>
  );
}
export function Empty({
  title,
  children,
  icon = "book",
}: {
  title: string;
  children: ReactNode;
  icon?: string;
}) {
  // 后端连不上时空列表不是「还没有」：改渲染错误态。恢复后各视图自动重拉（useBackendReload）。
  const reachable = useBackendReachable();
  if (!reachable)
    return (
      <LoadError
        message={BACKEND_DOWN_MESSAGE}
        onRetry={() => void checkBackend()}
      />
    );
  return (
    <div className="empty">
      <div className="empty-icon">
        <Icon name={icon} />
      </div>
      <h3>{title}</h3>
      <p>{children}</p>
    </div>
  );
}
export function Badge({ value }: { value: string }) {
  return (
    <span
      className={`badge ${["completed", "success", "available", "ready"].includes(value) ? "good" : ["failed", "blocked"].includes(value) ? "bad" : ""}`}
    >
      <span />
      {statusNames[value] || value}
    </span>
  );
}
export function External({
  url,
  children,
}: {
  url: string;
  children: ReactNode;
}) {
  const href = safeUrl(url);
  return href ? (
    <a className="external-link" href={href} target="_blank" rel="noreferrer">
      {children}
      <Icon name="external" size={13} />
    </a>
  ) : (
    <span className="muted">无来源链接</span>
  );
}
