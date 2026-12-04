interface Props {
  message: string;
  /** 是否已有上一份数据在屏（提示数据可能滞后）。 */
  stale: boolean;
  onDismiss: () => void;
}

/** 顶部轻量错误条：请求失败时出现，不遮挡/不清空已有数据。 */
export function ErrorBar({ message, stale, onDismiss }: Props) {
  return (
    <div className="error-bar" role="alert">
      <span className="status-dot off" aria-hidden="true" />
      <span className="error-text">{message}</span>
      {stale ? <span className="error-stale">正在显示最近一次数据，自动重试中…</span> : null}
      <button type="button" className="error-close" onClick={onDismiss} aria-label="关闭错误提示">
        ×
      </button>
    </div>
  );
}
