import { LEVEL_META, type Level, type LevelStats } from "@wscf/shared";
import { useEffect, useRef, useState } from "react";
import type { ServiceStatusState } from "../lib/degradation";
import { ServiceStatusBar } from "./ServiceStatusBar";

interface Props {
  stats: LevelStats | null;
  online: boolean;
  hasData: boolean;
  /** 在押人数（当前范围 state.inmates.length；无数据为 null）。 */
  inmateCount?: number | null;
  /** AI-6：/api/services 离线服务状态（顶部状态条；旧后端 known=false）。 */
  serviceStatus: ServiceStatusState;
}

const LEVELS: Level[] = [1, 2, 3];
const WEEKDAY = ["星期日", "星期一", "星期二", "星期三", "星期四", "星期五", "星期六"];

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

/** 当前入口端口 → 后台端口映射（生产 8502→8501、本地 preview 8082→8081、dev 5174→5173）。 */
const ADMIN_PORT_SWITCH: Record<string, number> = {
  "8502": 8501,
  "8082": 8081,
  "5174": 5173,
};

function envAdminOrigin(): string {
  try {
    const env = (import.meta as { env?: Record<string, string | undefined> }).env;
    return (env && env.VITE_ADMIN_ORIGIN) || "";
  } catch {
    return "";
  }
}

/** 后台地址：同一 host 的对应后台端口（同标签页跳转，带 from=8502）。 */
export function adminSwitchUrl(): string {
  const fallback = "http://127.0.0.1:8501/?from=8502";
  if (typeof window === "undefined") return fallback;
  const override = envAdminOrigin();
  if (override) return override.replace(/\/$/, "") + "/?from=8502";
  const { protocol, hostname, port } = window.location;
  const host = hostname || "127.0.0.1";
  const scheme = protocol === "https:" ? "https:" : "http:";
  const target = ADMIN_PORT_SWITCH[port || ""] || 8501;
  return scheme + "//" + host + ":" + target + "/?from=8502";
}

/** 秒级时钟：L1 签收倒计时 / 在线时长需要每秒刷新。 */
function useNow(): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  return now;
}

/** R5：时钟格式与消息行一致（YYYY-MM-DD HH:MM，无秒）。 */
function clockText(now: Date): string {
  return (
    now.getFullYear() +
    "-" +
    pad2(now.getMonth() + 1) +
    "-" +
    pad2(now.getDate()) +
    " " +
    pad2(now.getHours()) +
    ":" +
    pad2(now.getMinutes())
  );
}

function dateText(now: Date): string {
  return WEEKDAY[now.getDay()];
}

/**
 * 顶栏（R5 视觉升级）：
 * 品牌 logo + 标题/副标 + 在线胶囊；中间 6 项 KPI（L1/L2/L3/24h 警情/在押/在线时长）；
 * 右侧本地时钟（2026-12-15 09:15，无秒）+ 蓝色「切换后台」按钮（8501）。
 */
export function Header({ stats, online, hasData, inmateCount = null, serviceStatus }: Props) {
  const now = useNow();
  /** 在线时长起点：首次 online 起算，离线清零。 */
  const onlineSinceRef = useRef<number | null>(null);
  if (online) {
    if (onlineSinceRef.current === null) onlineSinceRef.current = now.getTime();
  } else {
    onlineSinceRef.current = null;
  }
  const uptimeSeconds =
    onlineSinceRef.current === null
      ? 0
      : Math.max(0, Math.floor((now.getTime() - onlineSinceRef.current) / 1000));

  const connection = online ? "online" : hasData ? "offline" : "idle";
  const connectionText = online ? "系统在线" : hasData ? "连接中断" : "连接中";
  const adminUrl = adminSwitchUrl();
  /** 24h 分级警情 = L1+L2+L3（stats.total 含正常转写，不当作警情数）。 */
  const graded = stats ? stats.l1 + stats.l2 + stats.l3 : null;
  const total = graded;

  const pct = (count: number | null): number | null =>
    count === null || total === null || total <= 0 ? null : Math.round((count / total) * 100);

  return (
    <>
      <header className="header">
        <div className="brand">
          <span className="brand-logo" aria-hidden="true">
            监
          </span>
          <div className="brand-text">
            <h1>监所智能管理大屏</h1>
            <div className="brand-sub">监所风险态势 · 实时监测</div>
          </div>
          <span className={"status-pill " + connection} aria-live="polite">
            <span className={"status-dot " + connection} aria-hidden="true" />
            {connectionText}
          </span>
        </div>

        <div className="kpi-row" aria-label="近 24 小时消息计数">
          <span className="kpi-scope">近24h消息</span>
          {LEVELS.map((level) => {
            const meta = LEVEL_META[level];
            const count = stats ? stats[level === 1 ? "l1" : level === 2 ? "l2" : "l3"] : null;
            const share = pct(count);
            return (
              <div
                key={level}
                className={"kpi-cell kpi-cell--l" + level}
                style={{ color: meta.color }}
                title={"近 24h L" + level + "（" + meta.zh + "）消息 " + (count === null ? "-" : count) + " 条" + (share === null ? "" : " · 占 " + share + "%")}
              >
                <span className="kpi-label">
                  L{level} <em>{meta.zh}</em>
                </span>
                <span className="kpi-value">{count === null ? "—" : count}</span>
              </div>
            );
          })}
          <div
            className="kpi-cell kpi-cell--total"
            title={
              "近 24h 分级消息合计（L1+L2+L3）" +
              (stats ? " · 同期全部消息 " + stats.total + " 条" : "")
            }
          >
            <span className="kpi-label">24h 分级</span>
            <span className="kpi-value">{total === null ? "—" : total}</span>
          </div>
          <div className="kpi-cell kpi-cell--inmates" title="当前监区/监室范围内在押人数">
            <span className="kpi-label">在押</span>
            <span className="kpi-value">{inmateCount === null ? "—" : inmateCount}</span>
          </div>
          <div className="kpi-cell kpi-cell--uptime" title="本次大屏数据在线时长">
            <span className="kpi-label">在线时长</span>
            <span className="kpi-value">
              {pad2(Math.floor(uptimeSeconds / 3600))}:{pad2(Math.floor(uptimeSeconds / 60) % 60)}:
              {pad2(uptimeSeconds % 60)}
            </span>
          </div>
        </div>

        <div className="header-right">
          <div className="hclock">
            <div className="hclock-time" title={clockText(now)}>
              {clockText(now)}
            </div>
            <div className="hclock-date">{dateText(now)}</div>
          </div>
          <a
            className="header-switch"
            href={adminUrl}
            title="切换到后台管理（8501）"
            data-from="8502"
          >
            切换后台
          </a>
        </div>
      </header>
      <ServiceStatusBar status={serviceStatus} />
    </>
  );
}
