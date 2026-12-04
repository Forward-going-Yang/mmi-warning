import { LEVEL_META, type Level, type LevelStats } from "@wscf/shared";

interface Props {
  stats: LevelStats | null;
  online: boolean;
  hasData: boolean;
}

const LEVELS: Level[] = [1, 2, 3];

/** 顶栏：标题 + 在线状态点 + 近 24h L1/L2/L3 统计 chips。 */
export function Header({ stats, online, hasData }: Props) {
  const connection = online ? "online" : hasData ? "offline" : "idle";
  const connectionText = online ? "系统在线" : hasData ? "连接中断" : "连接中";

  return (
    <header className="header">
      <div className="brand">
        <span className={"status-dot " + connection} aria-hidden="true" />
        <div className="brand-text">
          <h1>监所智能管理大屏</h1>
          <div className="brand-sub">PRISON RISK MONITOR · REAL-TIME</div>
        </div>
        <span className={"status-pill " + connection}>
          <span className={"status-dot " + connection} aria-hidden="true" />
          {connectionText}
        </span>
      </div>

      <div className="header-right">
        <span className="header-caption">近 24 小时</span>
        <div className="stat-chips">
          {LEVELS.map((level) => {
            const meta = LEVEL_META[level];
            const count = stats ? stats[level === 1 ? "l1" : level === 2 ? "l2" : "l3"] : null;
            return (
              <div
                key={level}
                className="stat-chip"
                style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
              >
                <span className="stat-level">{meta.label}</span>
                <span className="stat-count">{count === null ? "—" : count}</span>
              </div>
            );
          })}
        </div>
      </div>
    </header>
  );
}
