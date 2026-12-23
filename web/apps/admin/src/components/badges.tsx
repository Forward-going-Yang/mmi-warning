import type { ReactNode } from "react";
import { LEVEL_META } from "@wscf/shared";
import type { AreaRef, Level } from "@wscf/shared";
import { deviationMeta, deviationScoreText, riskMeta } from "../lib/labels";

export function LevelBadge({ level, compact = false }: { level: Level | null | undefined; compact?: boolean }) {
  if (level !== 1 && level !== 2 && level !== 3) return <span className="muted">-</span>;
  const meta = LEVEL_META[level];
  return (
    <span
      className="level-badge"
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border, fontWeight: meta.weight }}
    >
      {compact ? meta.label : meta.zh}
    </span>
  );
}

export function RiskBadge({ level }: { level: string | null | undefined }) {
  const meta = riskMeta(level);
  if (!meta) return <span className="muted">-</span>;
  return (
    <span
      className="status-pill"
      style={{ color: meta.color, borderColor: meta.color + "66", background: meta.color + "14" }}
    >
      <span className="dot" style={{ background: meta.color }} />
      {meta.label}
    </span>
  );
}

/**
 * 偏离徽标：亢奋（橙红）/ 低落（蓝）/ 正常（绿）。
 * - 文案「偏离·亢奋 7.9」；「正常」只显示「偏离·正常」，不带分数；
 * - emotion 为空或旧 emotion2vec 英文标签时返回 null（不展示旧情绪）。
 */
export function DeviationBadge({
  emotion,
  score,
  showScore = true,
}: {
  emotion: string | null | undefined;
  score?: number | null;
  showScore?: boolean;
}) {
  // 四态常显：空值/旧标签也按「未评估」展示，避免后台忽隐忽现
  const meta = deviationMeta(emotion) ?? deviationMeta("未评估");
  if (!meta) return null;
  const scoreText =
    showScore && (meta.key === "high" || meta.key === "low") ? deviationScoreText(score) : "";
  const text = meta.key === "high" || meta.key === "low" ? "偏离·" + meta.label : meta.label;
  return (
    <span
      className={"deviation-badge deviation-" + meta.key}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
      title={meta.hint + (scoreText ? "｜偏离分 " + scoreText : "")}
    >
      {text}
      {scoreText ? <span className="deviation-score">{scoreText}</span> : null}
    </span>
  );
}

export function OnlineBadge({ online }: { online: boolean }) {
  const color = online ? "#2fbf8f" : "#e5544b";
  return (
    <span
      className="status-pill"
      style={{ color, borderColor: color + "55", background: color + "12" }}
    >
      <span className={online ? "dot dot-online" : "dot"} style={{ background: color }} />
      {online ? "在线" : "离线"}
    </span>
  );
}

export function DeviceStatusBadge({ status, online }: { status: string | null | undefined; online: boolean }) {
  if (status === "maintenance") {
    return (
      <span className="status-pill" style={{ color: "#e8a33d", borderColor: "#e8a33d55", background: "#e8a33d12" }}>
        <span className="dot" style={{ background: "#e8a33d" }} />
        维护中
      </span>
    );
  }
  return <OnlineBadge online={online} />;
}

export function PersonCell({ name, sub }: { name: string; sub?: ReactNode }) {
  const first = name ? name.slice(0, 1) : "?";
  return (
    <span className="person">
      <span className="person-avatar">{first}</span>
      <span className="person-name">
        <span>{name || "-"}</span>
        {sub ? <span className="person-sub">{sub}</span> : null}
      </span>
    </span>
  );
}

export function AreaChips({ areas }: { areas: AreaRef[] | null | undefined }) {
  if (!areas || areas.length === 0) return <span className="muted">-</span>;
  return (
    <span className="chip-list">
      {areas.map((area) => (
        <span className="mini-chip" key={area.area_id}>
          {area.name}
        </span>
      ))}
    </span>
  );
}

export function UnreadCount({ count }: { count: number }) {
  if (!count) return <span className="muted">0</span>;
  return <span className="unread-count">{count}</span>;
}
