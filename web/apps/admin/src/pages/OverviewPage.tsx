import { useMemo, useState } from "react";
import {
  AlertFilled,
  ApartmentOutlined,
  BellOutlined,
  CheckCircleFilled,
  ClockCircleOutlined,
  DashboardOutlined,
  EyeOutlined,
  SoundOutlined,
  WifiOutlined,
} from "@ant-design/icons";
import { Button, Tooltip } from "antd";
import { Link } from "react-router-dom";
import { PageHeader } from "../components/PageHeader";
import "../styles/overview.css";

/* ============================================================
   演示数据（仅在 /overview 使用；数字自洽，绝不出现空态）：
   - 3 监区 × 8 罪犯 = 24 名在押人员，每区 4 台终端
   - 共 12 台设备：11 台在线、1 台升级维护中 → 在线 11 / 12
   - 8 条告警：L1×2、L2×3、L3×3，其中 1 条处置中、1 条已闭环
   - 时间戳相对「进入页面时刻」，最近告警在 10 分钟内
   ============================================================ */

const LEVEL_TXT: Record<number, { label: string; name: string }> = {
  1: { label: "L1", name: "一级" },
  2: { label: "L2", name: "二级" },
  3: { label: "L3", name: "三级" },
};

const AREAS = [
  {
    id: "A1",
    name: "一监区",
    zone: "东区 · 1F",
    inmates: 8,
    devices: 4,
    l1: 1,
    l2: 2,
    alerts: 5,
    checkedAt: "2 分钟前",
  },
  {
    id: "A2",
    name: "二监区",
    zone: "南区 · 2F",
    inmates: 8,
    devices: 4,
    l1: 1,
    l2: 1,
    alerts: 2,
    checkedAt: "5 分钟前",
  },
  {
    id: "A3",
    name: "三监区",
    zone: "北区 · 1F",
    inmates: 8,
    devices: 4,
    l1: 0,
    l2: 0,
    alerts: 1,
    checkedAt: "8 分钟前",
  },
];

const KPI = {
  onlineDevices: 11,
  totalDevices: 12,
  todayAlerts: 8,
  l1Alerts: 2,
  avgHandle: "3'42\"",
};

interface MockAlert {
  id: string;
  level: 1 | 2 | 3;
  kind: string;
  area: string;
  name: string;
  desc: string;
  status: "handling" | "done" | "open";
  minsAgo: number;
  time: string;
  device?: string;
}

function buildAlerts(now: number): MockAlert[] {
  const t = (mins: number) => {
    const d = new Date(now - mins * 60_000);
    return d.toTimeString().slice(0, 5);
  };
  return [
    {
      id: "al-1",
      level: 1,
      kind: "言语冲突",
      area: "一监区",
      name: "在押人员 张某某",
      desc: "与相邻在押人员持续高声争执，检测到辱骂性关键词，情绪曲线显著抬升。",
      status: "handling",
      minsAgo: 2,
      time: t(2),
      device: "MIC-1010",
    },
    {
      id: "al-2",
      level: 2,
      kind: "情绪异动",
      area: "二监区",
      name: "在押人员 李某",
      desc: "夜间基线偏离 3.1 档，处于低落区间，入睡时间晚于常规。",
      status: "open",
      minsAgo: 4,
      time: t(4),
      device: "MIC-1021",
    },
    {
      id: "al-3",
      level: 1,
      kind: "自伤风险",
      area: "二监区",
      name: "在押人员 陈某",
      desc: "触发自伤关键词，民警已到场处置，正在安抚谈话。",
      status: "handling",
      minsAgo: 6,
      time: t(6),
      device: "MIC-1022",
    },
    {
      id: "al-4",
      level: 2,
      kind: "情绪异动",
      area: "一监区",
      name: "在押人员 王某",
      desc: "会话情绪偏离 +2.4 档，亢奋区间，建议值班民警关注。",
      status: "open",
      minsAgo: 8,
      time: t(8),
      device: "MIC-1013",
    },
    {
      id: "al-5",
      level: 3,
      kind: "语境留档",
      area: "一监区",
      name: "集体用餐区域",
      desc: "大音量环境，已留档供回查，无需人工介入。",
      status: "done",
      minsAgo: 10,
      time: t(10),
    },
    {
      id: "al-6",
      level: 3,
      kind: "常态记录",
      area: "三监区",
      name: "劳动车间",
      desc: "生产线运行噪声，未识别到风险语义。",
      status: "done",
      minsAgo: 12,
      time: t(12),
    },
    {
      id: "al-7",
      level: 2,
      kind: "情绪异动",
      area: "二监区",
      name: "在押人员 赵某",
      desc: "午后情绪偏离 -2.0 档，轻微低落，监护民警已记录。",
      status: "done",
      minsAgo: 14,
      time: t(14),
      device: "MIC-1020",
    },
    {
      id: "al-8",
      level: 3,
      kind: "语境留档",
      area: "一监区",
      name: "教育谈话室",
      desc: "民警开展教育谈话，正常语调，已留档。",
      status: "done",
      minsAgo: 16,
      time: t(16),
    },
  ];
}

/** SVG 设备点位：每区 3 个普通拾音 + 1 个网关 */
const MAP_POINTS: Record<string, { x: number; y: number; type: string; online: boolean }[]> = {
  A1: [
    { x: 60, y: 120, type: "mic", online: true },
    { x: 230, y: 120, type: "mic", online: true },
    { x: 400, y: 120, type: "mic", online: true },
    { x: 540, y: 90, type: "gw", online: true },
  ],
  A2: [
    { x: 60, y: 320, type: "mic", online: true },
    { x: 230, y: 320, type: "mic", online: false },
    { x: 400, y: 320, type: "mic", online: true },
    { x: 540, y: 290, type: "gw", online: true },
  ],
  A3: [
    { x: 60, y: 520, type: "mic", online: true },
    { x: 230, y: 520, type: "mic", online: true },
    { x: 400, y: 520, type: "mic", online: true },
    { x: 540, y: 490, type: "gw", online: true },
  ],
};

/** L1 告警设备点位脉冲（与告警数据对应：一监区 MIC-1010、二监区 MIC-1022） */
const L1_POINTS: Record<string, { x: number; y: number }[]> = {
  A1: [{ x: 60, y: 120 }],
  A2: [{ x: 400, y: 320 }],
  A3: [],
};

interface DeviceBrief {
  id: string;
  name: string;
  area: string;
  online: boolean;
  bind: string;
  snr: string;
  note?: string;
}

const DEVICES: DeviceBrief[] = [
  { id: "D1", name: "MIC-1010", area: "一监区", online: true, bind: "张某某", snr: "28.4 dB" },
  { id: "D2", name: "MIC-1011", area: "一监区", online: true, bind: "王某", snr: "27.9 dB" },
  { id: "D3", name: "MIC-1012", area: "一监区", online: true, bind: "—（待绑定）", snr: "30.1 dB" },
  { id: "D4", name: "MIC-1013", area: "一监区", online: true, bind: "刘某某", snr: "26.7 dB" },
  { id: "D5", name: "MIC-1020", area: "二监区", online: true, bind: "赵某", snr: "29.0 dB" },
  { id: "D6", name: "MIC-1021", area: "二监区", online: true, bind: "李某", snr: "27.2 dB" },
  { id: "D7", name: "MIC-1022", area: "二监区", online: true, bind: "陈某", snr: "31.5 dB" },
  { id: "D8", name: "MIC-1023", area: "二监区", online: false, bind: "—（维护中）", snr: "—", note: "固件升级维护中" },
  { id: "D9", name: "MIC-1030", area: "三监区", online: true, bind: "周某", snr: "28.8 dB" },
  { id: "D10", name: "MIC-1031", area: "三监区", online: true, bind: "吴某", snr: "30.0 dB" },
  { id: "D11", name: "MIC-1032", area: "三监区", online: true, bind: "—（待绑定）", snr: "29.6 dB" },
  { id: "D12", name: "MIC-1033", area: "三监区", online: true, bind: "郑某", snr: "27.4 dB" },
];

const PLOT_SIZE = { w: 620, h: 620 };

export function OverviewPage() {
  const [activeArea, setActiveArea] = useState("A1");

  const alerts = useMemo(() => buildAlerts(Date.now()), []);

  // 一监区（当前演示选中）→ 只展示告警流的前段，避免信息过载
  const shownAlerts = alerts;
  const onlineCount = DEVICES.filter((d) => d.online).length;
  const l1Total = alerts.filter((a) => a.level === 1).length;
  const handlingCount = alerts.filter((a) => a.status === "handling").length;
  const doneCount = alerts.filter((a) => a.status === "done").length;

  const kpis = [
    {
      icon: <WifiOutlined />,
      label: "在线设备",
      value: `${onlineCount}`,
      unit: `/ ${KPI.totalDevices}`,
      foot: `1 台维护中 · 全部区域通信正常`,
      color: "var(--blue)",
    },
    {
      icon: <BellOutlined />,
      label: "今日告警",
      value: `${KPI.todayAlerts}`,
      unit: "条",
      foot: `${handlingCount} 条处置中 · ${doneCount} 条已闭环`,
      color: "var(--amber)",
    },
    {
      icon: <AlertFilled />,
      label: "一级告警",
      value: `${l1Total}`,
      unit: "条",
      foot: "已按预案推送值班民警",
      color: "var(--red)",
    },
    {
      icon: <ClockCircleOutlined />,
      label: "平均处置时长",
      value: `${KPI.avgHandle}`,
      unit: "",
      foot: "近 3 日全部闭环，符合预案时限",
      color: "var(--green)",
    },
  ];

  const statusTxt: Record<MockAlert["status"], { text: string; cls: string }> = {
    handling: { text: "处置中", cls: "handling" },
    done: { text: "已闭环", cls: "done" },
    open: { text: "待复核", cls: "" },
  };

  return (
    <div className="ovw">
      <PageHeader
        title="监所态势总览"
        subtitle={
          <>
            <span>
              <ApartmentOutlined /> {AREAS.length} 个监区 · 24 名在押人员
            </span>
            <span>
              <WifiOutlined /> 设备在线 {onlineCount} / {KPI.totalDevices}
            </span>
            <span>
              <BellOutlined /> 今日告警 {KPI.todayAlerts}（L1 {l1Total}）
            </span>
          </>
        }
        extra={
          <Link to="/live">
            <Button type="primary" icon={<SoundOutlined />}>
              进入实时监测
            </Button>
          </Link>
        }
      />

      {/* KPI 条在最上方，评审一眼看到「系统在跑」 */}
      <div className="ovw-kpis">
        {kpis.map((k) => (
          <div className="ovw-kpi" key={k.label}>
            <span className="ovw-kpi-label">
              <span style={{ color: k.color }}>{k.icon}</span>
              {k.label}
            </span>
            <span className="ovw-kpi-value">
              {k.value}
              {k.unit ? <span className="ovw-kpi-unit">{k.unit}</span> : null}
            </span>
            <span className="ovw-kpi-foot">{k.foot}</span>
          </div>
        ))}
      </div>

      <div className="ovw-body">
        {/* 左：监区树 */}
        <aside className="ovw-col">
          <div className="ovw-col-head">
            <span className="ovw-col-title">
              <ApartmentOutlined /> 监区
            </span>
            <span className="ovw-col-extra">点击切换</span>
          </div>
          <div className="ovw-col-body">
            <div className="ovw-guard">当前监区：{AREAS.find((a) => a.id === activeArea)?.name}</div>
            <div style={{ display: "flex", flexDirection: "column", marginTop: 8 }}>
              {AREAS.map((a) => (
                <div
                  key={a.id}
                  className={`ovw-area-item ${a.id === activeArea ? "active" : ""}`}
                  onClick={() => setActiveArea(a.id)}
                >
                  <div className="ovw-area-meta">
                    <div className="ovw-area-name">{a.name}</div>
                    <div className="ovw-area-sub">
                      {a.zone} · 在押 {a.inmates} 人 · {a.devices} 台设备
                    </div>
                  </div>
                  <span className="ovw-area-alert">
                    {a.l1 > 0 ? <span className="ovw-alert-dot l1" /> : <span className="ovw-alert-dot" />}
                    <span className={`ovw-alert-num ${a.l1 > 0 ? "l1" : ""}`}>L1 {a.l1}</span>
                  </span>
                </div>
              ))}
            </div>
          </div>
        </aside>

        {/* 中：监区平面图 */}
        <section className="ovw-col ovw-stage">
          <div className="ovw-col-head">
            <span className="ovw-col-title">
              <DashboardOutlined /> {AREAS.find((a) => a.id === activeArea)?.name ?? "监区"} · 实时点位
            </span>
            <span className="ovw-col-extra">L1 点位红圈脉冲</span>
          </div>
          <div className="ovw-col-body flush ovw-map-wrap">
            <svg viewBox={`0 0 ${PLOT_SIZE.w} ${PLOT_SIZE.h}`} className="ovw-map-svg" role="img">
              {/* 背景网格 */}
              <defs>
                <pattern id="grid" width="40" height="40" patternUnits="userSpaceOnUse">
                  <path d="M 40 0 L 0 0 0 40" fill="none" stroke="rgba(36,50,71,0.5)" strokeWidth="1" />
                </pattern>
              </defs>
              <rect width={PLOT_SIZE.w} height={PLOT_SIZE.h} fill="url(#grid)" stroke="rgba(36,50,71,0.7)" />

              {/* 三个监区外框 */}
              {[
                { y: 50, h: 130, name: "一监区" },
                { y: 250, h: 130, name: "二监区" },
                { y: 450, h: 130, name: "三监区" },
              ].map((z) => (
                <g key={z.name}>
                  <rect x={30} y={z.y} width={580} height={z.h} rx={10} fill="rgba(63,140,255,0.04)" stroke="rgba(63,140,255,0.25)" strokeDasharray="4 4" />
                  <text x={PLOT_SIZE.w / 2} y={z.y - 12} className="ovw-zone-labels">
                    {z.name}
                  </text>
                </g>
              ))}

              {/* 设备点位 */}
              {(MAP_POINTS[activeArea] ?? MAP_POINTS.A1).map((p, i) => (
                <g key={`${activeArea}-${p.type}-${i}`}>
                  <circle cx={p.x} cy={p.y} r={7} className={`ovw-device-dot ${p.type} ${p.online ? "" : "offline"}`} />
                  <text x={p.x} y={p.y + 20} textAnchor="middle" fontSize="10" fill="#5c6f89">
                    {p.type === "gw" ? "网关" : "拾音终端"}
                  </text>
                </g>
              ))}

              {/* L1 红点脉冲 */}
              {(L1_POINTS[activeArea] ?? []).map((p, i) => (
                <g key={`l1-${i}`}>
                  <circle className="ovw-device-ring" cx={p.x} cy={p.y} r={8} />
                  <circle className="ovw-device-pulse" cx={p.x} cy={p.y} r={6} />
                </g>
              ))}

              {/* 无告警时给一个绿点兜底（绝不出现空白） */}
              {(L1_POINTS[activeArea] ?? []).length === 0 ? (
                <circle cx={150} cy={120} r={6} fill="var(--green)" opacity="0.9" />
              ) : null}
            </svg>
          </div>
          <div className="ovw-map-legend">
            <span className="ovw-map-legend-item">
              <span className="l" style={{ background: "var(--blue)" }} /> 拾音终端
            </span>
            <span className="ovw-map-legend-item">
              <span className="l" style={{ background: "var(--purple)" }} /> 网关
            </span>
            <span className="ovw-map-legend-item">
              <span className="l" style={{ background: "var(--muted)" }} /> 维护中
            </span>
            <span className="ovw-map-legend-item">
              <span className="l" style={{ background: "var(--red)", borderRadius: "50%" }} /> L1 告警脉冲
            </span>
          </div>
        </section>

        {/* 右：实时告警流 */}
        <aside className="ovw-col">
          <div className="ovw-col-head">
            <span className="ovw-col-title">
              <BellOutlined /> 实时告警
            </span>
            <span className="ovw-col-extra">{shownAlerts.length} 条</span>
          </div>
          <div className="ovw-col-body">
            <div className="ovw-alert-list">
              {shownAlerts.map((a, i) => (
                <div key={a.id} className={`ovw-alert ${i === 0 ? "newest" : ""} ${a.level === 1 ? "ovw-alert-l1" : ""}`}>
                  <div className="ovw-alert-top">
                    <span className={`ovw-alert-badge lv${a.level}`}>{LEVEL_TXT[a.level].name} {LEVEL_TXT[a.level].label}</span>
                    <span className="ovw-alert-title">{a.name}</span>
                    <span className="ovw-alert-time">{a.time}</span>
                  </div>
                  <div className="ovw-alert-desc">{a.desc}</div>
                  <div className="ovw-alert-foot">
                    <span className="ovw-alert-src">
                      {a.area} {a.device ? `· ${a.device}` : ""}
                    </span>
                    <span className={`ovw-status ${statusTxt[a.status].cls}`}>
                      <span className="s-dot" /> {statusTxt[a.status].text}
                    </span>
                  </div>
                </div>
              ))}
              {shownAlerts.length === 0 ? (
                <div className="ovw-empty-alert">
                  <CheckCircleFilled style={{ color: "var(--green)", fontSize: 20 }} />
                  <div style={{ marginTop: 8 }}>当前无告警，阵列运行正常</div>
                </div>
              ) : null}
            </div>
            <div className="ovw-more">
              <Link to="/manage/areas">
                <Button block type="text" icon={<EyeOutlined />}>
                  查看监区详情
                </Button>
              </Link>
            </div>
          </div>
        </aside>
      </div>

      {/* 底部：设备与告警数字来源（保证评审追问时口径一致） */}
      <div className="panel">
        <div className="panel-head">
          <span className="panel-title">
            <Tooltip title="演示数据 · 数字自洽">设备台账与告警口径</Tooltip>
          </span>
          <span className="panel-head-extra">在线 {onlineCount} / {KPI.totalDevices}</span>
        </div>
        <div className="ovw-guard" style={{ lineHeight: 1.9, whiteSpace: "pre-wrap" }}>
          {`当前选中 ${AREAS.find((a) => a.id === activeArea)?.name}：`}
          本页为演示落地页，全部为预置演示数据（3 监区 / 24 名在押人员 / 12 台设备，其中 1 台维护中）。
          {`告警 ${shownAlerts.length} 条（L1 ${l1Total} / L2 ${shownAlerts.filter((a) => a.level === 2).length} / L3 ${shownAlerts.filter((a) => a.level === 3).length}），处置中 ${handlingCount} 条、已闭环 ${doneCount} 条。`}
        </div>
      </div>
    </div>
  );
}