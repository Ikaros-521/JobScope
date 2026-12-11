import { Button } from "./ui";
import { BaseModal } from "./BaseModal";

// 统一确认框（2026-11-24）：全站确认类交互一律用本组件，禁用 window.confirm 原生弹窗。
// 原生弹窗会阻塞页面 JS 主线程（自动化验收里点到它 evaluate 永不返回），样式也不随主题。
// danger=true 用于不可逆/覆盖类操作：确认键走红色按钮，且默认聚焦「取消」，回车不会直接触发。
// 2026-12-11 批次 3：遮罩 / Esc / 焦点交给 BaseModal，与其它弹窗同一套约定（原先这里
// 的 Esc 独自挂在 window 上，其余弹窗各自写在面板上，是两套机制）。
export function ConfirmDialog({
  title,
  message,
  confirmLabel = "确认",
  cancelLabel = "取消",
  danger = false,
  busy = false,
  onConfirm,
  onCancel,
}: {
  title: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <BaseModal
      className="confirm-modal"
      labelledBy="confirm-dialog-title"
      onClose={onCancel}
      busy={busy}
    >
      <h2 id="confirm-dialog-title">{title}</h2>
      <p className="muted body-small">{message}</p>
      <div className="modal-actions">
        <button
          type="button"
          className="button secondary"
          onClick={onCancel}
          disabled={busy}
          autoFocus={danger}
        >
          {cancelLabel}
        </button>
        <Button
          type="button"
          className={danger ? "button danger" : "button primary"}
          busy={busy}
          autoFocus={!danger}
          onClick={onConfirm}
        >
          {confirmLabel}
        </Button>
      </div>
    </BaseModal>
  );
}
