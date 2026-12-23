import { offlineChipText, type ServiceStatusState } from "../lib/degradation";

interface Props {
  /** useServiceStatus() 的返回值；旧后端 / 未解析出服务列表时 known=false。 */
  status: ServiceStatusState;
}

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

/** 最近一次成功解析服务列表的时间 → HH:MM:SS；无时间显示占位（不伪装新鲜）。 */
function clockText(ts: number | null): string {
  if (ts === null || !Number.isFinite(ts)) return "--:--:--";
  const date = new Date(ts);
  return pad2(date.getHours()) + ":" + pad2(date.getMinutes()) + ":" + pad2(date.getSeconds());
}

/** chip 悬停：短名 + 原始状态 + 受影响的大屏能力（原始字段便于值班排查）。 */
function chipTitle(service: { label: string; state: string; hint: string }): string {
  return service.label + "（" + service.state + "）" + (service.hint ? " · " + service.hint : "");
}

/**
 * AI-6 顶部服务离线状态条（合同 §8/§9）：
 * 只列出**明确离线**的服务；全部在线、或旧后端没有 /api/services（known=false）时
 * 返回 null —— 不渲染「全部在线」，不伪造服务可用。
 */
export function ServiceStatusBar({ status }: Props) {
  if (!status.known || status.offline.length === 0) return null;

  const offline = status.offline;
  const updated = clockText(status.checkedAt);
  const summary = offline.map((service) => service.label + "（" + service.state + "）").join("、");

  return (
    <div
      className="v2-svc-bar"
      role="status"
      aria-live="polite"
      title={"服务离线 " + offline.length + " 项：" + summary + " · 最近更新 " + updated}
    >
      <span className="v2-svc-dot" aria-hidden="true" />
      <span className="v2-svc-kicker">服务状态</span>
      <span className="v2-svc-list">
        {offline.map((service) => (
          <span
            key={service.id}
            className="v2-svc-chip"
            data-service={service.id}
            title={chipTitle(service)}
          >
            {offlineChipText(service)}
          </span>
        ))}
      </span>
      <span className="v2-svc-meta">最近更新 {updated}</span>
    </div>
  );
}
