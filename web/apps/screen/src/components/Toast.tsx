export interface ToastMessage {
  kind: "error" | "info";
  text: string;
}

interface Props {
  toast: ToastMessage | null;
  onClose: () => void;
}

/** 底部轻量提示（音频过期 / 不可用等一次性错误），不遮挡已有数据。 */
export function Toast({ toast, onClose }: Props) {
  if (!toast) return null;
  return (
    <div className={"toast toast--" + toast.kind} role="alert">
      <span className="toast-dot" aria-hidden="true" />
      <span className="toast-text">{toast.text}</span>
      <button type="button" className="toast-close" onClick={onClose} aria-label="关闭提示">
        ×
      </button>
    </div>
  );
}
