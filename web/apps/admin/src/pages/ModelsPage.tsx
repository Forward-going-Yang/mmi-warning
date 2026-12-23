/**
 * 模型服务开关页（AI-5：8501 六开关 + 套餐 + 一键全关）。
 *
 * 数据源（合同 §5，先 mock 开发、AI-1 上线即直连）：
 * - GET  /api/services            → 8 个服务单元状态（state/host/port/healthy/backend/requires/always_on）；
 * - POST /api/services/{id}/start|stop → 202 {job_id}，后续用 GET /api/services/jobs/{job_id} 跟随真实输出；
 * - POST /api/services/preset     → 只写期望状态（返回 on/off），绝不启动；
 * - GET  /api/services/consistency → {expected, actual}，用于期望卡片高亮与偏差提示。
 *
 * 页面结构：
 * - 六张可关服务卡（LLM / ASR / 情绪 / 向量 / KWS / AED），每卡一个独立开关 + 状态灯 + host:port +
 *   backend + 依赖提示 + 关闭后影响；开关只在校验通过后出现（未解锁 return null，不做 CSS 隐藏）。
 * - 常开底座行（ingest / grading / portal）：灰置并写明不可关原因；
 * - 顶部套餐下拉（小监狱 / 标准 / 大监狱 / 自定义）+「应用套餐」：只写期望不启动，期望卡片高亮；
 * - 「一键全关」：反序（LLM → AED → KWS → 向量 → 情绪 → ASR）二次确认后逐个 stop，失败不阻塞后续；
 * - 保留 HMR 解锁（featureFlags 源码开关 1 秒内生效 + 后端 flag 2 秒兜底）、命令终端（真实 job 输出）、
 *   锁定态自动探测、HTTP 失败自动重试一次、构建更新自动刷新（?demo=1 只提示）。
 *
 * 不在前端伪造任何状态：卡片只展示 /api/services 的真实探测结果与 job 终态。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { App as AntdApp, Button, Checkbox, Modal, Select, Switch } from "antd";
import {
  CheckCircleFilled,
  CloseCircleFilled,
  CloseOutlined,
  ExclamationCircleFilled,
  LockOutlined,
  PoweroffOutlined,
  ReloadOutlined,
  SyncOutlined,
  WarningFilled,
} from "@ant-design/icons";
import { ApiError, THEME, formatTs } from "@wscf/shared";
import { EmptyState } from "../components/EmptyState";
import { ErrorAlert } from "../components/ErrorAlert";
import { PageHeader } from "../components/PageHeader";
import { useBuildReload } from "../hooks/useBuildReload";
import { isLiveControlEnabled, subscribeLiveControl } from "../lib/featureFlags";
import {
  applyPreset,
  errorMessage,
  fetchControlUnlock,
  fetchModelCards,
  fetchServiceJob,
  fetchServices,
  fetchServicesConsistency,
  startService,
  stopService,
} from "../lib/portal";
import type { ModelCardInfo, ServiceInfo, ServiceJob, ServicePreset } from "../lib/portal";
import "../styles/models.css";
import "../styles/models-services.css";

type Phase = "online" | "degraded" | "checking" | "offline" | "failed" | "unknown";
type ControlAction = "start" | "stop";
type TerminalState = "running" | "succeeded" | "failed";

interface ServiceMeta {
  id: string;
  short: string;
  name: string;
  role: string;
  host: string;
  port: number;
  backend: string;
  requires: string[];
  /** 关闭该服务后的判级影响（降级矩阵 §8）。 */
  impact: string;
  /** 额外汇总提示（如 LLM 需要 GPU）。 */
  tip?: string;
}

interface FixedMeta {
  id: string;
  name: string;
  role: string;
  host: string;
  port: number;
  reason: string;
}

interface ServiceView {
  meta: ServiceMeta;
  info: ServiceInfo | null;
  pending: ControlAction | undefined;
  phase: Phase;
  /** 期望上线：true / 期望关闭：false / 未设置套餐：null。 */
  wanted: boolean | null;
  actualOn: boolean;
  drift: boolean;
  depsUnmet: string[];
}

interface PresetMeta {
  label: string;
  desc: string;
  services: string[];
}

interface TerminalSession {
  title: string;
  lines: string[];
  state: TerminalState;
  startedAt: number;
  endedAt: number | null;
}

interface AllOffState {
  running: boolean;
  done: number;
  total: number;
  failures: string[];
  finishedAt: number | null;
}

const POLL_INTERVAL_MS = 3_000;
const UNLOCK_POLL_MS = 2_000;
const JOB_POLL_MS = 600;
const STATE_POLL_MS = 900;
const CONTROL_TIMEOUT_MS = 120_000;
const TERMINAL_AUTO_CLOSE_MS = 5_000;
const FX_MS = 950;
const UNLOCK_FX_STORAGE_KEY = "wscf.services.unlockFxPlayed";

/** 六张可关服务卡（顺序即展示顺序：LLM / ASR / 情绪 / 向量 / KWS / AED）。 */
const SERVICE_CATALOG: ServiceMeta[] = [
  {
    id: "asr",
    short: "ASR",
    name: "SenseVoice-Small",
    role: "语音转写",
    host: "xb",
    port: 8081,
    backend: "cpu",
    requires: ["ingest"],
    impact: "关闭后：无文字转写；KWS/AED 证据最高 L2（无转写证据）。",
  },
  {
    id: "llm",
    short: "LLM",
    name: "Qwen2.5-7B-Instruct-AWQ",
    role: "语义判级 · 场景门控 · AI 批注",
    host: "xb",
    port: 8000,
    backend: "cuda",
    requires: [],
    impact: "关闭后：语义/场景/AI 批注/委员会全关，判级退化为规则 L1/L2/L3（规则判级 · 无 LLM）。",
    tip: "GPU ≥ 8GB",
  },
  {
    id: "emotion",
    short: "情绪",
    name: "情绪基线（emotion2vec + 个人基线）",
    role: "情绪三态 · 基线偏离",
    host: "xb",
    port: 8082,
    backend: "cpu",
    requires: ["ingest"],
    impact: "关闭后：情绪三态与偏离证据隐藏（情绪未启用）。",
  },
  {
    id: "vector",
    short: "向量",
    name: "bge-m3",
    role: "黑话向量检索",
    host: "xb",
    port: 8083,
    backend: "cpu",
    requires: [],
    impact: "关闭后：黑话识别与解释消失（黑话未启用）。",
  },
  {
    id: "kws",
    short: "KWS",
    name: "sherpa-onnx KWS",
    role: "关键词唤醒",
    host: "local",
    port: 8770,
    backend: "cpu",
    requires: ["ingest"],
    impact: "关闭后：关键词声学证据关闭（声学未启用）。",
  },
  {
    id: "aed",
    short: "AED",
    name: "PANNs CNN14",
    role: "声学事件",
    host: "local",
    port: 8771,
    backend: "cpu",
    requires: ["ingest"],
    impact: "关闭后：声学事件证据关闭（声学未启用）。",
  },
];

/** 常开底座（任务书 §3：ingest / grading / portal 灰置并注明原因）。 */
const FIXED_CATALOG: FixedMeta[] = [
  {
    id: "ingest",
    name: "音频入口 ingest",
    role: "板子上传 · 断句 · 分发",
    host: "local",
    port: 8765,
    reason: "常开：全站唯一音频入口，关闭即全停（合同 §11）",
  },
  {
    id: "grading",
    name: "判级 API grading",
    role: "规则引擎 · 线索 · 推送 · 签收",
    host: "xb",
    port: 8080,
    reason: "本页固定常开；按合同可关（只存不判），降级请用 wscfctl stop grading",
  },
  {
    id: "portal",
    name: "管理后台 portal",
    role: "8501 后台 · 8502 大屏",
    host: "local",
    port: 8501,
    reason: "常开：平台入口，不在服务开关内（合同 §11）",
  },
];

const SWITCHABLE_IDS: string[] = ["llm", "asr", "emotion", "vector", "kws", "aed"];

/** 一键全关顺序：依赖反序（LLM → AED → KWS → 向量 → 情绪 → ASR）。 */
const STOP_ORDER: string[] = ["llm", "aed", "kws", "vector", "emotion", "asr"];

/** 套餐定义（需求书 §3：只设期望，不自动启动；ingest/grading 常开自动包含）。 */
const PRESET_META: Record<ServicePreset, PresetMeta> = {
  small: {
    label: "小监狱",
    desc: "转写 / 情绪 / KWS / AED + 规则判级，不含 7B 大模型与黑话向量",
    services: ["ingest", "grading", "asr", "emotion", "kws", "aed"],
  },
  standard: {
    label: "标准",
    desc: "小监狱 + 黑话向量（bge-m3）",
    services: ["ingest", "grading", "asr", "emotion", "vector", "kws", "aed"],
  },
  big: {
    label: "大监狱",
    desc: "全部 8 个服务（含 Qwen2.5-7B 语义判级）",
    services: ["ingest", "kws", "aed", "asr", "emotion", "vector", "llm", "grading"],
  },
  custom: {
    label: "自定义",
    desc: "逐项勾选期望上线服务（只写期望，不启动）",
    services: [],
  },
};

const PRESET_OPTIONS: Array<{ value: ServicePreset; label: string }> = [
  { value: "small", label: "小监狱" },
  { value: "standard", label: "标准" },
  { value: "big", label: "大监狱" },
  { value: "custom", label: "自定义" },
];

const PHASE_META: Record<Phase, { label: string; color: string }> = {
  online: { label: "运行中", color: THEME.green },
  degraded: { label: "健康异常", color: THEME.amber },
  checking: { label: "执行中", color: THEME.blue },
  offline: { label: "已关闭", color: THEME.muted },
  failed: { label: "异常", color: THEME.red },
  unknown: { label: "未知", color: THEME.muted },
};

const PHASE_CARD_CLASS: Record<Phase, string> = {
  online: "mdl-online",
  degraded: "mdl-idle is-degraded",
  checking: "mdl-checking",
  offline: "mdl-idle",
  failed: "mdl-failed",
  unknown: "mdl-idle",
};

const TERMINAL_STATE_LABEL: Record<TerminalState, string> = {
  running: "执行中",
  succeeded: "成功",
  failed: "失败",
};

const PORTAL_FALLBACK: ServiceInfo = {
  id: "portal",
  state: "running",
  host: "local",
  port: 8501,
  healthy: true,
  backend: null,
  requires: [],
  always_on: true,
};

function stamp(): string {
  return formatTs(Date.now(), false);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, ms);
  });
}

function labelOf(id: string): string {
  const meta = SERVICE_CATALOG.find((item) => item.id === id);
  if (meta) return meta.short;
  const fixed = FIXED_CATALOG.find((item) => item.id === id);
  return fixed ? fixed.name : id;
}

function targetStateLabel(action: ControlAction): string {
  return action === "start" ? "running" : "stopped";
}

function isStateReached(info: ServiceInfo, action: ControlAction): boolean {
  if (action === "start") return info.state === "running";
  return info.state === "stopped" || (info.state as string) === "offline";
}

function resolvePhase(info: ServiceInfo | null, pending: ControlAction | undefined): Phase {
  if (pending === "start" || info?.state === "starting") return "checking";
  if (pending === "stop" || info?.state === "stopping") return "checking";
  if (!info) return "unknown";
  if (info.state === "running") return info.healthy ? "online" : "degraded";
  if (info.state === "failed") return "failed";
  if (info.state === "stopped") return "offline";
  return "unknown";
}

/** AI-1 systemd state → 中文（确认弹窗 / 终端日志展示用，未知值原样透传）。 */
function stateZhOf(info: ServiceInfo | null): string {
  if (!info) return "未知";
  const labels: Record<string, string> = {
    running: "运行中",
    stopped: "已关闭",
    starting: "启动中",
    stopping: "停止中",
    failed: "异常",
    unknown: "未知",
  };
  return labels[info.state] ?? info.state;
}

/** 后端返回可能是数组/包裹对象：这里做一次防御性归一（不伪造状态，只收敛类型）。 */
function normalizeServices(raw: unknown): ServiceInfo[] {
  if (!Array.isArray(raw)) return [];
  const result: ServiceInfo[] = [];
  raw.forEach((item) => {
    if (!item || typeof item !== "object") return;
    const record = item as Record<string, unknown>;
    const id = String(record.id ?? "").trim();
    if (!id) return;
    const portValue = typeof record.port === "number" ? record.port : Number(record.port);
    result.push({
      id,
      state: (typeof record.state === "string" ? record.state : "unknown") as ServiceInfo["state"],
      host: typeof record.host === "string" && record.host.length > 0 ? record.host : "local",
      port: Number.isFinite(portValue) ? portValue : null,
      healthy: record.healthy === true,
      backend: typeof record.backend === "string" && record.backend.length > 0 ? record.backend : null,
      requires: Array.isArray(record.requires)
        ? record.requires.filter((entry): entry is string => typeof entry === "string")
        : [],
      always_on: record.always_on === true,
    });
  });
  return result;
}

function normalizeIds(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  raw.forEach((item) => {
    if (typeof item === "string" && item.trim().length > 0) seen.add(item.trim());
    if (item && typeof item === "object") {
      const id = (item as Record<string, unknown>).id;
      if (typeof id === "string" && id.trim().length > 0) seen.add(id.trim());
    }
  });
  return Array.from(seen);
}

function switchableOf(ids: string[]): string[] {
  const wanted = new Set(ids.filter((id) => SWITCHABLE_IDS.includes(id)));
  return SWITCHABLE_IDS.filter((id) => wanted.has(id));
}

function sameMembers(left: string[], right: string[]): boolean {
  if (left.length !== right.length) return false;
  return left.every((item) => right.includes(item));
}

function derivePreset(expected: string[] | null): ServicePreset | null {
  if (!expected) return null;
  const expectedSwitchable = switchableOf(expected);
  const candidates: ServicePreset[] = ["big", "standard", "small"];
  for (const key of candidates) {
    if (sameMembers(expectedSwitchable, switchableOf(PRESET_META[key].services))) return key;
  }
  return "custom";
}

function isBusyError(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 409 || error.code === "E_BUSY");
}

function isRetryableControlError(error: unknown): boolean {
  if (error instanceof ApiError) {
    return error.status !== 400 && error.status !== 401 && error.status !== 403 && error.status !== 404 && error.status !== 409;
  }
  return true;
}

function hasPlayedUnlockFx(): boolean {
  try {
    if (typeof window === "undefined") return false;
    return window.sessionStorage.getItem(UNLOCK_FX_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function markUnlockFxPlayed(): void {
  try {
    if (typeof window === "undefined") return;
    window.sessionStorage.setItem(UNLOCK_FX_STORAGE_KEY, "1");
  } catch {
    // sessionStorage 不可用时退化为当前内存会话只播一次。
  }
}

/* ------------------------------ 顶部统计卡 ------------------------------ */

interface StatCardProps {
  label: string;
  value: ReactNode;
  color: string;
  foot: ReactNode;
  dot?: boolean;
  roll?: boolean;
}

function StatCard({ label, value, color, foot, dot = false, roll = false }: StatCardProps) {
  return (
    <div className={"mdl-stat" + (roll ? " is-rolling" : "")}>
      <span className="mdl-stat-glow" style={{ background: color }} />
      <div className="mdl-stat-label">{label}</div>
      <div className="mdl-stat-value" style={{ color }}>
        {dot ? <span className="mdl-stat-dot" style={{ background: color, boxShadow: "0 0 12px " + color }} /> : null}
        {value}
      </div>
      <div className="mdl-stat-foot" title={typeof foot === "string" ? foot : undefined}>
        {foot}
      </div>
    </div>
  );
}

/* ------------------------------ 六开关卡片 ------------------------------ */

interface ServiceCardProps {
  meta: ServiceMeta;
  index: number;
  view: ServiceView;
  models?: ModelCardInfo[];
  unlocked: boolean;
  controlLocked: boolean;
  arming: boolean;
  successFx: boolean;
  failFx: boolean;
  errorText: string | null;
  onToggle: (id: string, checked: boolean) => void;
}

function ServiceCard(props: ServiceCardProps) {
  const { meta, index, view, models, unlocked, controlLocked, arming, successFx, failFx, errorText, onToggle } = props;
  const { info, pending, phase, wanted, drift } = view;
  const phaseMeta = PHASE_META[phase];
  const scanning = phase === "checking";
  const isOn = view.actualOn || pending === "start";
  const host = info?.host ?? meta.host;
  const port = info?.port ?? meta.port;
  const hostText = host === "local" ? "本机" : host;
  const cardClass = [
    "mdl-card",
    PHASE_CARD_CLASS[phase],
    wanted === true ? "is-expected-on" : "",
    wanted === false && view.actualOn ? "is-expected-off" : "",
    pending !== undefined ? "is-ctrl-running" : "",
    successFx ? "is-ctrl-success" : "",
    failFx ? "is-ctrl-failed" : "",
    errorText ? "is-last-failed" : "",
    arming ? "is-arming" : "",
  ]
    .filter((item) => item.length > 0)
    .join(" ");
  const expectText = wanted === null
    ? ""
    : wanted
      ? drift ? "期望上线 · 未启动" : "期望上线"
      : drift ? "期望关闭 · 仍在运行" : "期望关闭";
  return (
    <div
      className={cardClass}
      style={{ "--mdl-accent": phaseMeta.color, "--mdl-arm-index": index } as CSSProperties}
      data-testid={"svc-card-" + meta.id}
    >
      {scanning ? <span className="mdl-scan" aria-hidden="true" /> : null}
      {scanning ? (
        <span className="mdl-progress" aria-hidden="true">
          <span />
        </span>
      ) : null}
      {successFx ? <span className="mdl-impact" aria-hidden="true" /> : null}
      {successFx ? <span className="mdl-ctrl-glow" aria-hidden="true" /> : null}
      {failFx ? <span className="mdl-ctrl-flash" aria-hidden="true" /> : null}

      <div className="mdl-card-head">
        <span className="mdl-index">{String(index + 1).padStart(2, "0")}</span>
        <span className="mdl-state" style={{ color: phaseMeta.color }}>
          {scanning ? (
            <SyncOutlined spin />
          ) : (
            <span className="mdl-dot" style={{ background: phaseMeta.color, boxShadow: "0 0 10px " + phaseMeta.color }} />
          )}
          {phaseMeta.label}
        </span>
      </div>

      <div className="mdl-name">{meta.name}</div>
      <div className="mdl-role">{meta.role} · {hostText}</div>

      <div className="mdl-tags">
        <span className="mdl-chip mdl-chip-mono">{hostText}:{port}</span>
        {meta.requires.length > 0 ? (
          <span className={"mdl-chip" + (view.depsUnmet.length > 0 ? " is-warn" : "")}>
            {"依赖 " + meta.requires.join("/") + (view.depsUnmet.length > 0 ? " 未就绪" : " · 已就绪")}
          </span>
        ) : (
          <span className="mdl-chip is-muted">无外部依赖</span>
        )}
        {meta.tip ? <span className="mdl-chip is-warn">{meta.tip}</span> : null}
        {wanted !== null ? (
          <span
            className={"mdl-expect-chip " + (wanted ? "is-on" : "is-off") + (drift ? " is-drift" : "")}
            data-testid={"expected-" + meta.id}
          >
            {expectText}
          </span>
        ) : null}
      </div>

      {models && models.length > 0 ? (
        <div className="mdl-models" data-testid={"svc-models-" + meta.id}>
          {models.map((model) => (
            <div className="mdl-model-row" key={model.id}>
              <span className={"mdl-model-dot" + (model.healthy ? " is-on" : " is-off")} />
              <span className="mdl-model-name">{model.name}</span>
              <span className="mdl-model-role">{model.role}</span>
              <span className={"mdl-model-state" + (model.healthy ? "" : " is-off")}>
                {model.healthy ? "在线" : "离线"}
              </span>
              {model.role === "复核" ? <span className="mdl-model-chip">随语义常开</span> : null}
            </div>
          ))}
        </div>
      ) : null}

      <div className="mdl-detail">
        {phase === "checking" ? (
          <span className="mdl-checking-text">
            <SyncOutlined spin /> {pending === "stop" ? "正在停止服务，等待 systemd 收敛…" : "正在启动服务，等待 job 与健康检查…"}
          </span>
        ) : null}
        {phase === "online" ? (
          <>
            <CheckCircleFilled style={{ color: THEME.green }} />
            <span className="mdl-online-detail">健康检查通过 · 延迟与版本由服务自报</span>
          </>
        ) : null}
        {phase === "degraded" ? (
          <>
            <WarningFilled style={{ color: THEME.amber }} />
            <span style={{ color: "rgba(232, 163, 61, 0.92)" }}>进程运行中，但健康检查未通过；判级按降级矩阵处理</span>
          </>
        ) : null}
        {phase === "offline" ? (
          <>
            <CloseCircleFilled style={{ color: THEME.muted }} />
            <span className="muted">服务已关闭；开启后重新加入链路</span>
          </>
        ) : null}
        {phase === "failed" ? (
          <>
            <CloseCircleFilled style={{ color: THEME.red }} />
            <span className="mdl-fail-detail">systemd failed 或最近一次启停失败，请查看命令终端</span>
          </>
        ) : null}
        {phase === "unknown" ? (
          <span className="muted">
            {info === null
              ? "未在 /api/services 返回该服务（注册表未就绪或探测失败）"
              : "状态未知：systemd 单元未安装或目标主机不可达（AI-1 探测 2s 超时）"}
          </span>
        ) : null}
      </div>




      <div className="mdl-switch-row">
        <span className="mdl-foot-meta">
          {unlocked
            ? isOn ? "已开启 · 关闭将触发降级" : "已关闭 · 开启后重新加入链路"
            : "只读模式"}
        </span>
        {unlocked ? (
          <Switch
            id={"svc-switch-" + meta.id}
            size="small"
            checked={isOn}
            loading={pending !== undefined}
            disabled={controlLocked}
            checkedChildren="开"
            unCheckedChildren="关"
            onChange={(checked) => onToggle(meta.id, checked)}
          />
        ) : (
          <span className="mdl-toggle-hint">
            <LockOutlined /> 控制未开启
          </span>
        )}
      </div>
    </div>
  );
}

/* ------------------------------ 常开底座卡片 ------------------------------ */

function FixedCard({ item, info }: { item: FixedMeta; info: ServiceInfo | null }) {
  const running = info !== null && (info.state === "running" || info.state === "starting");
  const healthy = info !== null && info.healthy && running;
  const color = info === null ? THEME.muted : healthy ? THEME.green : running ? THEME.amber : THEME.red;
  const host = info?.host ?? item.host;
  const port = info?.port ?? item.port;
  return (
    <div className="mdl-fixed-card" data-testid={"fixed-" + item.id}>
      <span className="mdl-dot" style={{ background: color, boxShadow: "0 0 10px " + color }} />
      <div style={{ minWidth: 0, flex: 1 }}>
        <div className="mdl-fixed-head">
          <span>{item.name}</span>
          <span className="mdl-chip is-muted">常开</span>
          <LockOutlined className="mdl-fixed-lock" />
        </div>
        <div className="mdl-fixed-reason" title={item.reason}>{item.role} · {item.reason}</div>
      </div>
      <span className="mdl-chip mdl-chip-mono">{host === "local" ? "本机" : host}:{port}</span>
    </div>
  );
}

/* ------------------------------ 页面 ------------------------------ */

export function ModelsPage() {
  const { message, modal } = AntdApp.useApp();

  const [services, setServices] = useState<ServiceInfo[] | null>(null);
  const [modelCards, setModelCards] = useState<ModelCardInfo[] | null>(null);
  const [loadError, setLoadError] = useState<unknown>(null);
  const [expectedIds, setExpectedIds] = useState<string[] | null>(null);
  const [lastUpdated, setLastUpdated] = useState<number | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [pendingMap, setPendingMap] = useState<Partial<Record<string, ControlAction>>>({});
  const [serviceErrors, setServiceErrors] = useState<Record<string, string>>({});
  const [unlocked, setUnlocked] = useState<boolean>(() => isLiveControlEnabled());
  const [unlockFx, setUnlockFx] = useState(0);
  const [arming, setArming] = useState(false);
  const [terminal, setTerminal] = useState<TerminalSession | null>(null);
  const [allOff, setAllOff] = useState<AllOffState | null>(null);
  const [presetDraft, setPresetDraft] = useState<ServicePreset>("big");
  const [presetApplying, setPresetApplying] = useState(false);
  const [customOpen, setCustomOpen] = useState(false);
  const [customPick, setCustomPick] = useState<string[]>([]);
  const [successId, setSuccessId] = useState<string | null>(null);
  const [failId, setFailId] = useState<string | null>(null);
  const [statRoll, setStatRoll] = useState(false);

  const mountedRef = useRef(true);
  const servicesRef = useRef<ServiceInfo[] | null>(null);
  const pendingRef = useRef<Partial<Record<string, ControlAction>>>({});
  const pollInFlightRef = useRef(false);
  const pollAbortRef = useRef<AbortController | null>(null);
  const pollFailedRef = useRef(false);
  const unlockAbortRef = useRef<AbortController | null>(null);
  const sourceUnlockedRef = useRef<boolean>(isLiveControlEnabled());
  const backendUnlockedRef = useRef<boolean>(false);
  const unlockedRef = useRef<boolean>(isLiveControlEnabled());
  const allOffRef = useRef(false);
  const terminalRef = useRef<HTMLPreElement | null>(null);
  const hudTimerRef = useRef<number | null>(null);
  const armingTimerRef = useRef<number | null>(null);
  const fxTimerRef = useRef<number | null>(null);
  const statRollTimerRef = useRef<number | null>(null);

  useEffect(() => {
    servicesRef.current = services;
  }, [services]);

  // 语义卡片的模型子行（7B 主判 / 4B 复核）：真实探测 /v1/models，失败不伪造在线。
  useEffect(() => {
    let cancelled = false;
    async function loadModels(): Promise<void> {
      try {
        const data = await fetchModelCards();
        if (!cancelled) setModelCards(Array.isArray(data) ? data : []);
      } catch {
        if (!cancelled) setModelCards(null);
      }
    }
    void loadModels();
    const timer = window.setInterval(() => {
      if (typeof document === "undefined" || !document.hidden) void loadModels();
    }, 10_000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (hudTimerRef.current !== null) window.clearTimeout(hudTimerRef.current);
      if (armingTimerRef.current !== null) window.clearTimeout(armingTimerRef.current);
      if (fxTimerRef.current !== null) window.clearTimeout(fxTimerRef.current);
      if (statRollTimerRef.current !== null) window.clearTimeout(statRollTimerRef.current);
    };
  }, []);

  function applyServices(data: ServiceInfo[]): void {
    servicesRef.current = data;
    if (!mountedRef.current) return;
    setServices(data);
    setLoadError(null);
    setLastUpdated(Date.now());
  }

  async function pollOnce(force = false): Promise<boolean> {
    if (typeof document !== "undefined" && document.hidden) return false;
    if (pollInFlightRef.current) return false;
    pollInFlightRef.current = true;
    const controller = new AbortController();
    pollAbortRef.current = controller;
    try {
      const data = await fetchServices(controller.signal);
      if (controller.signal.aborted) return false;
      if (typeof document !== "undefined" && document.hidden) return false;
      pollFailedRef.current = false;
      applyServices(normalizeServices(data));
      return true;
    } catch (error) {
      if (controller.signal.aborted) return false;
      if (!pollFailedRef.current) {
        pollFailedRef.current = true;
        message.warning("服务状态自动刷新失败，已保留上次结果");
      }
      if (servicesRef.current === null) setLoadError(error);
      return false;
    } finally {
      pollInFlightRef.current = false;
      if (pollAbortRef.current === controller) pollAbortRef.current = null;
    }
  }

  async function refreshConsistency(): Promise<void> {
    try {
      const data = await fetchServicesConsistency();
      const ids = normalizeIds(data?.expected);
      if (!mountedRef.current) return;
      setExpectedIds(ids.length > 0 ? ids : null);
    } catch {
      // 一致性接口未就绪（旧后端 / mock 早期）：保留本地期望，不影响页面。
    }
  }

  async function handleRefresh(): Promise<void> {
    if (refreshing) return;
    setRefreshing(true);
    try {
      const ok = await pollOnce(true);
      await refreshConsistency();
      if (ok) message.success("服务状态已刷新");
    } finally {
      if (mountedRef.current) setRefreshing(false);
    }
  }

  function playUnlockFx(): void {
    setUnlockFx((value) => value + 1);
    setArming(true);
    if (hudTimerRef.current !== null) window.clearTimeout(hudTimerRef.current);
    hudTimerRef.current = window.setTimeout(() => {
      hudTimerRef.current = null;
      setUnlockFx(0);
    }, FX_MS);
    if (armingTimerRef.current !== null) window.clearTimeout(armingTimerRef.current);
    armingTimerRef.current = window.setTimeout(() => {
      armingTimerRef.current = null;
      setArming(false);
    }, 1600);
    message.success("实时控制已解锁");
  }

  function syncUnlocked(): void {
    const next = sourceUnlockedRef.current || backendUnlockedRef.current;
    if (next === unlockedRef.current) return;
    const previous = unlockedRef.current;
    unlockedRef.current = next;
    if (!mountedRef.current) return;
    setUnlocked(next);
    if (previous || !next) return;
    if (hasPlayedUnlockFx()) return;
    markUnlockFxPlayed();
    playUnlockFx();
  }

  /* 运行期源码开关订阅：改 featureFlags.ts 触发 HMR 后 1 秒内把新值推给页面。 */
  useEffect(() => {
    return subscribeLiveControl((enabled: boolean) => {
      sourceUnlockedRef.current = enabled === true;
      syncUnlocked();
    });
    // 仅挂载一次：syncUnlocked 只读写 ref 与 setState。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* 后端 flag 兜底轮询：2s 一次；隐藏暂停；恢复补拉；卸载 abort。 */
  useEffect(() => {
    if (typeof document === "undefined") return;
    let disposed = false;
    let timer: number | null = null;
    const stopTimer = (): void => {
      if (timer !== null) {
        window.clearInterval(timer);
        timer = null;
      }
    };
    const startTimer = (): void => {
      if (disposed || timer !== null) return;
      timer = window.setInterval(() => {
        void pollUnlock();
      }, UNLOCK_POLL_MS);
    };
    async function pollUnlock(): Promise<void> {
      if (document.hidden) return;
      if (unlockAbortRef.current !== null) return;
      const controller = new AbortController();
      unlockAbortRef.current = controller;
      try {
        const result = await fetchControlUnlock(controller.signal);
        if (controller.signal.aborted || disposed) return;
        backendUnlockedRef.current = result.enabled === true;
        syncUnlocked();
      } catch {
        // 解锁探测失败静默：保持当前状态，2s 后重试（401 由 lib/portal 统一跳登录）。
      } finally {
        if (unlockAbortRef.current === controller) unlockAbortRef.current = null;
      }
    }
    const handleVisibility = (): void => {
      if (document.hidden) {
        stopTimer();
        unlockAbortRef.current?.abort();
        unlockAbortRef.current = null;
        return;
      }
      void pollUnlock();
      startTimer();
    };
    if (!document.hidden) {
      void pollUnlock();
      startTimer();
    }
    document.addEventListener("visibilitychange", handleVisibility);
    return () => {
      disposed = true;
      stopTimer();
      unlockAbortRef.current?.abort();
      unlockAbortRef.current = null;
      document.removeEventListener("visibilitychange", handleVisibility);
    };
    // 仅挂载一次：pollUnlock / syncUnlocked 只读写 ref 与 setState。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /* 服务状态轮询：打开即探测一次 + 每 3 秒轮询；隐藏暂停，恢复补拉（§6.8 锁定态也探测）。 */
  useEffect(() => {
    let disposed = false;
    let timer: number | null = null;
    const stopTimer = (): void => {
      if (timer !== null) {
        window.clearInterval(timer);
        timer = null;
      }
    };
    const startTimer = (): void => {
      if (disposed || timer !== null) return;
      timer = window.setInterval(() => {
        void pollOnce();
      }, POLL_INTERVAL_MS);
    };
    const handleVisibility = (): void => {
      if (document.hidden) {
        stopTimer();
        pollAbortRef.current?.abort();
        pollAbortRef.current = null;
        return;
      }
      void pollOnce(true);
      void refreshConsistency();
      startTimer();
    };
    if (typeof document === "undefined" || !document.hidden) {
      void pollOnce(true);
      void refreshConsistency();
      startTimer();
    }
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibility);
    }
    return () => {
      disposed = true;
      stopTimer();
      pollAbortRef.current?.abort();
      pollAbortRef.current = null;
      if (typeof document !== "undefined") {
        document.removeEventListener("visibilitychange", handleVisibility);
      }
    };
    // 只挂载一次：pollOnce / refreshConsistency 只读写 ref 与 setState。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const buildDemo = useMemo(
    () => typeof window !== "undefined" && new URLSearchParams(window.location.search).get("demo") === "1",
    [],
  );
  const busyAny = Object.keys(pendingMap).length > 0 || (allOff?.running === true);
  useBuildReload({
    blocked: busyAny || presetApplying,
    demo: buildDemo,
    onUpdateAvailable: () => {
      message.warning("检测到新构建：?demo=1 不自动刷新，请手动刷新页面");
    },
  });

  /* 命令终端自动滚到底。 */
  useEffect(() => {
    if (!terminal) return;
    const node = terminalRef.current;
    if (node) node.scrollTop = node.scrollHeight;
  }, [terminal]);

  /* 成功 job 5 秒后自动收起终端；失败保持到下一次操作或手动关闭。 */
  useEffect(() => {
    if (!terminal || terminal.state !== "succeeded") return undefined;
    const timer = window.setTimeout(() => {
      setTerminal((prev) => (prev && prev.state === "succeeded" ? null : prev));
    }, TERMINAL_AUTO_CLOSE_MS);
    return () => window.clearTimeout(timer);
  }, [terminal?.state, terminal?.startedAt]);

  function openTerminal(title: string): void {
    setTerminal({ title, lines: [], state: "running", startedAt: Date.now(), endedAt: null });
  }

  function pushTerminal(line: string): void {
    if (!mountedRef.current) return;
    setTerminal((prev) => (prev ? { ...prev, lines: [...prev.lines, line] } : prev));
  }

  function closeTerminal(state: TerminalState, failReason?: string): void {
    if (!mountedRef.current) return;
    setTerminal((prev) => {
      if (!prev) return prev;
      const lines = failReason ? [...prev.lines, "[" + stamp() + "] " + failReason] : prev.lines;
      return { ...prev, lines, state, endedAt: Date.now() };
    });
  }

  function flashResult(id: string, ok: boolean): void {
    if (!mountedRef.current) return;
    if (ok) {
      setFailId(null);
      setSuccessId(id);
      setStatRoll(true);
    } else {
      setSuccessId(null);
      setFailId(id);
    }
    if (fxTimerRef.current !== null) window.clearTimeout(fxTimerRef.current);
    fxTimerRef.current = window.setTimeout(() => {
      fxTimerRef.current = null;
      setSuccessId(null);
      setFailId(null);
    }, ok ? FX_MS : 260);
    if (ok) {
      if (statRollTimerRef.current !== null) window.clearTimeout(statRollTimerRef.current);
      statRollTimerRef.current = window.setTimeout(() => {
        statRollTimerRef.current = null;
        setStatRoll(false);
      }, FX_MS);
    }
  }

  function markPending(id: string, action: ControlAction): void {
    pendingRef.current = { ...pendingRef.current, [id]: action };
    setPendingMap(pendingRef.current);
  }

  function clearPending(id: string): void {
    const next: Partial<Record<string, ControlAction>> = { ...pendingRef.current };
    delete next[id];
    pendingRef.current = next;
    if (mountedRef.current) setPendingMap(next);
  }

  function serviceInfoOf(id: string): ServiceInfo | null {
    const list = servicesRef.current ?? [];
    return list.find((item) => item.id === id) ?? null;
  }

  function isServiceOn(id: string): boolean {
    const info = serviceInfoOf(id);
    if (!info) return false;
    return info.state === "running" || info.state === "starting";
  }

  /** 跟随 job：把真实 output 增量追加到命令终端；404 时视为旧后端无 job 端点。 */
  async function followJob(jobId: string): Promise<{ ok: boolean; error: string; unavailable: boolean }> {
    const deadline = Date.now() + CONTROL_TIMEOUT_MS;
    let printed = 0;
    let lastLine = "";
    while (Date.now() < deadline) {
      try {
        const job: ServiceJob = await fetchServiceJob(jobId);
        const output = Array.isArray(job.output) ? job.output.map((line) => String(line)) : [];
        for (let index = printed; index < output.length; index += 1) {
          pushTerminal("[" + stamp() + "] " + output[index]);
        }
        if (output.length > 0) lastLine = output[output.length - 1];
        printed = output.length;
        if (job.state === "succeeded") return { ok: true, error: "", unavailable: false };
        if (job.state === "failed") return { ok: false, error: job.error || lastLine || "job 执行失败", unavailable: false };
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) {
          return { ok: true, error: "", unavailable: true };
        }
      }
      await sleep(JOB_POLL_MS);
    }
    return { ok: false, error: lastLine || "job 跟踪超时", unavailable: false };
  }

  /** 等待真实状态收敛到目标（job 成功不代表 systemd 已完成，仍以 /api/services 为准）。 */
  async function waitForServiceState(serviceId: string, action: ControlAction): Promise<{ ok: boolean; error: string }> {
    const deadline = Date.now() + CONTROL_TIMEOUT_MS;
    while (Date.now() < deadline) {
      await sleep(STATE_POLL_MS);
      let info: ServiceInfo | null = null;
      try {
        const data = normalizeServices(await fetchServices());
        applyServices(data);
        info = data.find((item) => item.id === serviceId) ?? null;
      } catch {
        // 单次状态查询失败继续等待。
      }
      if (info && isStateReached(info, action)) return { ok: true, error: "" };
    }
    return {
      ok: false,
      error: "等待 " + labelOf(serviceId) + " 进入 " + targetStateLabel(action) + " 超时",
    };
  }

  async function performControl(serviceId: string, action: ControlAction): Promise<{ ok: boolean; reason: string }> {
    if (pendingRef.current[serviceId] !== undefined) {
      return { ok: false, reason: "该服务正在执行，请稍候" };
    }
    markPending(serviceId, action);
    if (mountedRef.current) {
      setServiceErrors((prev) => {
        const next = { ...prev };
        delete next[serviceId];
        return next;
      });
    }
    const startedAt = Date.now();
    try {
      let attempt = 1;
      let jobId = "";
      for (;;) {
        try {
          const accepted = action === "start" ? await startService(serviceId) : await stopService(serviceId);
          jobId = String(accepted?.job_id ?? "");
          pushTerminal(
            "[" + stamp() + "] POST /api/services/" + serviceId + "/" + action + " → 202 job_id=" + (jobId || "?"),
          );
          break;
        } catch (error) {
          if (attempt === 1 && isRetryableControlError(error)) {
            attempt = 2;
            pushTerminal(
              "[" + stamp() + "] 第 1 次请求失败：" + errorMessage(error) + "；1 秒后自动重试（第 2 次尝试）",
            );
            await sleep(900);
            continue;
          }
          throw error;
        }
      }
      if (jobId.length > 0) {
        const jobResult = await followJob(jobId);
        if (!jobResult.ok) throw new Error(jobResult.error || "启停 job 失败");
      }
      const stateResult = await waitForServiceState(serviceId, action);
      if (!stateResult.ok) throw new Error(stateResult.error);
      pushTerminal(
        "[" + stamp() + "] ✓ " + labelOf(serviceId) + " 已" + (action === "start" ? "启动" : "关闭") +
          "（耗时 " + Math.round((Date.now() - startedAt) / 100) / 10 + "s）",
      );
      return { ok: true, reason: "" };
    } catch (error) {
      const reason = isBusyError(error) ? "该服务正在执行，请稍候" : errorMessage(error);
      pushTerminal(
        "[" + stamp() + "] ✗ " + labelOf(serviceId) + " " + (action === "start" ? "启动" : "关闭") + "失败：" + reason,
      );
      if (mountedRef.current) {
        setServiceErrors((prev) => ({ ...prev, [serviceId]: reason }));
      }
      return { ok: false, reason };
    } finally {
      clearPending(serviceId);
    }
  }

  async function handleToggle(serviceId: string, checked: boolean): Promise<void> {
    if (!unlockedRef.current) return;
    if (allOffRef.current) {
      message.warning("一键全关进行中，请稍候");
      return;
    }
    const action: ControlAction = checked ? "start" : "stop";
    openTerminal(labelOf(serviceId) + " · " + (checked ? "启动服务" : "关闭服务"));
    const result = await performControl(serviceId, action);
    flashResult(serviceId, result.ok);
    if (result.ok) {
      closeTerminal("succeeded");
      message.success(labelOf(serviceId) + " 已" + (checked ? "启动" : "关闭"));
    } else {
      closeTerminal("failed", result.reason);
      message.error(labelOf(serviceId) + " " + (checked ? "启动" : "关闭") + "失败：" + result.reason);
    }
  }

  function handleAllOffClick(): void {
    if (!unlockedRef.current) return;
    if (allOffRef.current) return;
    if (Object.keys(pendingRef.current).length > 0) {
      message.warning("有服务正在执行，请稍候");
      return;
    }
    const targets = STOP_ORDER.filter((id) => isServiceOn(id));
    if (targets.length === 0) {
      message.info("六个可关服务均已关闭");
      return;
    }
    const items = targets.map((id, index) => {
      const meta = SERVICE_CATALOG.find((item) => item.id === id);
      const info = serviceInfoOf(id);
      return (
        <div className="mdl-confirm-item" key={id}>
          <span className="mdl-confirm-order">{String(index + 1).padStart(2, "0")}</span>
          <span className="mdl-batch-strong">{meta ? meta.short : id}</span>
          <span className="mdl-chip mdl-chip-mono">
            {(info?.host ?? meta?.host ?? "local") + ":" + (info?.port ?? meta?.port ?? "-")}
          </span>
          <span className="muted">{stateZhOf(info)}</span>
        </div>
      );
    });
    modal.confirm({
      title: "一键全关 · 二次确认",
      icon: <ExclamationCircleFilled style={{ color: THEME.red }} />,
      width: 580,
      content: (
        <div className="mdl-confirm">
          <div className="muted">
            {"将按依赖反序依次关闭以下 " + targets.length + " 个可关服务；ingest / grading / portal 常开，不在本页关闭。"}
          </div>
          <div className="mdl-confirm-list">{items}</div>
          <div className="mdl-custom-note">
            {"关闭后判级按降级矩阵处理：关 LLM → 规则判级；关 ASR → 最高 L2；关 KWS/AED → 对应声学证据关闭。"}
          </div>
        </div>
      ),
      okText: "按反序全部关闭",
      cancelText: "取消",
      okButtonProps: { danger: true, className: "mdl-alloff-ok" },
      onOk: () => runAllOff(targets),
    });
  }

  async function runAllOff(targets: string[]): Promise<void> {
    allOffRef.current = true;
    setAllOff({ running: true, done: 0, total: targets.length, failures: [], finishedAt: null });
    openTerminal("一键全关 · 按依赖反序停止 " + targets.length + " 个服务");
    pushTerminal("[" + stamp() + "] 反序：" + targets.map((id) => labelOf(id)).join(" → "));
    const failures: string[] = [];
    let done = 0;
    for (const serviceId of targets) {
      if (!mountedRef.current) break;
      pushTerminal("[" + stamp() + "] (" + (done + 1) + "/" + targets.length + ") 关闭 " + labelOf(serviceId));
      const result = await performControl(serviceId, "stop");
      done += 1;
      if (!result.ok) failures.push(labelOf(serviceId) + "：" + result.reason);
      setAllOff({ running: true, done, total: targets.length, failures: [...failures], finishedAt: null });
    }
    allOffRef.current = false;
    if (!mountedRef.current) return;
    setAllOff({ running: false, done, total: targets.length, failures: [...failures], finishedAt: Date.now() });
    if (failures.length === 0) {
      closeTerminal("succeeded");
      message.success("一键全关完成：已按反序关闭 " + done + " 个可关服务");
    } else {
      closeTerminal("failed", "以下服务关闭失败：" + failures.join("；"));
      message.error("一键全关完成，但 " + failures.length + " 个服务关闭失败，请查看命令终端");
    }
    await pollOnce(true);
  }

  async function submitPreset(preset: ServicePreset, plannedServices: string[]): Promise<boolean> {
    if (presetApplying) return false;
    setPresetApplying(true);
    openTerminal("套餐 · " + PRESET_META[preset].label);
    pushTerminal(
      "[" + stamp() + "] POST /api/services/preset " + JSON.stringify({ preset, services: plannedServices }),
    );
    try {
      const result = await applyPreset(preset, plannedServices);
      const expected = normalizeIds(result?.on ?? result?.expected);
      const nextExpected = expected.length > 0 ? expected : plannedServices;
      setExpectedIds(nextExpected);
      setPresetDraft(preset);
      pushTerminal(
        "[" + stamp() + "] 已写入期望状态：" + nextExpected.map((id) => labelOf(id)).join("、") + "（不启动任何服务）",
      );
      closeTerminal("succeeded");
      message.success("已应用「" + PRESET_META[preset].label + "」套餐期望：只写期望，不自动启动");
      void refreshConsistency();
      return true;
    } catch (error) {
      const notReady = error instanceof ApiError && error.status === 404;
      const reason = notReady
        ? "套餐接口未就绪（AI-1 /api/services/preset 未上线）"
        : errorMessage(error);
      pushTerminal("[" + stamp() + "] ✗ 套餐应用失败：" + reason);
      closeTerminal("failed", reason);
      message.error("应用套餐失败：" + reason);
      return false;
    } finally {
      if (mountedRef.current) setPresetApplying(false);
    }
  }

  function openCustomPreset(): void {
    const fromExpected = expectedIds ? expectedIds.filter((id) => SWITCHABLE_IDS.includes(id)) : [];
    const fromActual = SERVICE_CATALOG.filter((meta) => isServiceOn(meta.id)).map((meta) => meta.id);
    const fallback = ["asr", "emotion", "kws", "aed"];
    const base = fromExpected.length > 0 ? fromExpected : fromActual.length > 0 ? fromActual : fallback;
    setCustomPick(base);
    setCustomOpen(true);
  }

  async function handleCustomOk(): Promise<void> {
    const services = ["ingest", "grading"].concat(customPick);
    const ok = await submitPreset("custom", services);
    if (ok && mountedRef.current) setCustomOpen(false);
  }

  function handleApplyPreset(): void {
    if (!unlockedRef.current) {
      message.warning("当前为只读模式，无法修改期望状态");
      return;
    }
    if (presetApplying || allOffRef.current || Object.keys(pendingRef.current).length > 0) {
      message.warning("有服务正在执行，请稍候");
      return;
    }
    if (presetDraft === "custom") {
      openCustomPreset();
      return;
    }
    void submitPreset(presetDraft, PRESET_META[presetDraft].services);
  }

  const serviceMap = useMemo(() => {
    const map: Record<string, ServiceInfo> = {};
    (services ?? []).forEach((item) => {
      map[item.id] = item;
    });
    return map;
  }, [services]);

  const views = useMemo<ServiceView[]>(() => {
    return SERVICE_CATALOG.map((meta) => {
      const info = serviceMap[meta.id] ?? null;
      const pending = pendingMap[meta.id];
      const phase = resolvePhase(info, pending);
      const actualOn = info !== null && (info.state === "running" || info.state === "starting");
      const wanted = expectedIds === null ? null : expectedIds.includes(meta.id);
      const drift = wanted !== null && wanted !== actualOn;
      const depsUnmet = meta.requires.filter((dep) => {
        const depInfo = serviceMap[dep] ?? null;
        return depInfo === null || !depInfo.healthy;
      });
      return { meta, info, pending, phase, wanted, actualOn, drift, depsUnmet };
    });
  }, [serviceMap, pendingMap, expectedIds]);

  const activePreset = useMemo(() => derivePreset(expectedIds), [expectedIds]);
  const onCount = views.filter((view) => view.actualOn).length;
  const degradedCount = views.filter((view) => view.phase === "degraded").length;
  const drifts = views.filter((view) => view.drift);
  const expectedCount = expectedIds ? SERVICE_CATALOG.filter((meta) => expectedIds.includes(meta.id)).length : 0;
  const switchableExpected = expectedIds ? expectedIds.filter((id) => SWITCHABLE_IDS.includes(id)) : [];

  function fixedInfoOf(id: string): ServiceInfo | null {
    if (id === "portal") {
      return serviceMap.portal ?? serviceMap["portal-admin"] ?? serviceMap["portal-screen"] ?? PORTAL_FALLBACK;
    }
    return serviceMap[id] ?? null;
  }

  const fixedHealthy = FIXED_CATALOG.filter((item) => {
    const info = fixedInfoOf(item.id);
    return info !== null && info.healthy && (info.state === "running" || info.state === "starting");
  }).length;

  const batchClass =
    "mdl-batch" +
    (allOff?.running
      ? " is-running"
      : allOff?.finishedAt && allOff.failures.length > 0
        ? " is-failed"
        : allOff?.finishedAt && allOff.failures.length === 0
          ? " is-done"
          : "");

  const header = (
    <PageHeader
      title="模型服务开关"
      subtitle={
        <>
          <span>{lastUpdated ? "最近检测 " + formatTs(lastUpdated) : "正在首次探测服务状态…"}</span>
          <span>
            {unlocked
              ? "实时控制已解锁：逐卡真实启停，套餐只写期望不启动，状态每 3 秒自动刷新"
              : "只读模式：服务状态每 3 秒自动探测，控制开关未开启"}
          </span>
          {allOff?.running ? (
            <span className="mdl-running">
              <SyncOutlined spin /> 正在一键全关 {allOff.done}/{allOff.total}
            </span>
          ) : null}
          {!allOff?.running && Object.keys(pendingMap).length > 0 ? (
            <span className="mdl-running">
              <SyncOutlined spin /> 正在执行 {Object.keys(pendingMap).length} 个启停任务
            </span>
          ) : null}
        </>
      }
      extra={
        <div className="mdl-header-actions">
          {unlocked ? (
            <Button
              danger
              id="all-off"
              icon={<PoweroffOutlined />}
              loading={allOff?.running === true}
              disabled={busyAny || Object.keys(pendingMap).length > 0}
              onClick={handleAllOffClick}
            >
              {allOff?.running ? "一键全关 " + allOff.done + "/" + allOff.total : "一键全关"}
            </Button>
          ) : null}
          <Button
            id="refresh"
            icon={<ReloadOutlined />}
            loading={refreshing}
            onClick={() => {
              void handleRefresh();
            }}
          >
            刷新状态
          </Button>
        </div>
      }
    />
  );

  return (
    <div className="page-stack">
      {header}

      <div className="mdl-batch">
        <div className="mdl-preset-bar" data-testid="preset-bar">
          <span className="mdl-preset-label">套餐</span>
          <div data-testid="preset-select">
            <Select<ServicePreset>
              value={presetDraft}
              size="small"
              style={{ width: 132 }}
              options={PRESET_OPTIONS}
              disabled={!unlocked || busyAny}
              popupMatchSelectWidth={false}
              onChange={(value) => setPresetDraft(value)}
            />
          </div>
          <Button
            size="small"
            type="primary"
            id="preset-apply"
            loading={presetApplying}
            disabled={!unlocked || busyAny}
            onClick={handleApplyPreset}
          >
            应用套餐
          </Button>
          <span className="mdl-preset-badge" data-testid="preset-badge">
            {"当前 · " + (activePreset ? PRESET_META[activePreset].label : "未设置")}
          </span>
          <span className="mdl-preset-meta">{PRESET_META[presetDraft].desc}</span>
        </div>
      </div>

      <div className={batchClass} data-testid="status-bar">
        {allOff?.running ? (
          <>
            <span className="mdl-batch-strong">
              <SyncOutlined spin /> 一键全关进行中
            </span>
            <span>
              {"正在执行第 " + Math.min(allOff.done + 1, allOff.total) + " / " + allOff.total + " 个服务"}
            </span>
            <span className="mdl-batch-track">
              <span
                className="mdl-batch-fill"
                style={{ width: allOff.total > 0 ? Math.round((allOff.done / allOff.total) * 100) + "%" : "0%" }}
              />
            </span>
            <span className="mdl-batch-time">已完成 {allOff.done}/{allOff.total}</span>
            {allOff.failures.length > 0 ? (
              <span className="mdl-batch-fails">已失败：{allOff.failures.join("；")}</span>
            ) : null}
          </>
        ) : allOff?.finishedAt && allOff.failures.length > 0 ? (
          <>
            <ExclamationCircleFilled style={{ color: THEME.red }} />
            <span>
              一键全关完成 {allOff.done}/{allOff.total}，失败：{allOff.failures.join("；")}
            </span>
            <span className="mdl-batch-time">{formatTs(allOff.finishedAt)}</span>
          </>
        ) : allOff?.finishedAt ? (
          <>
            <CheckCircleFilled style={{ color: THEME.green }} />
            <span>一键全关：{allOff.done}/{allOff.total} 个可关服务已按反序关闭</span>
            <span className="mdl-batch-time">{formatTs(allOff.finishedAt)}</span>
          </>
        ) : unlocked ? (
          <>
            <CheckCircleFilled style={{ color: THEME.green }} />
            <span>
              实时控制已解锁：每张卡一个独立开关；「应用套餐」只写期望不启动；「一键全关」按反序 LLM → AED → KWS → 向量 → 情绪 → ASR 逐个关闭。
            </span>
          </>
        ) : (
          <>
            <ExclamationCircleFilled style={{ color: THEME.amber }} />
            <span>
              当前为只读模式：服务状态每 3 秒自动刷新；控制开关未开启。
            </span>
          </>
        )}
      </div>

      <div className="mdl-summary is-four">
        <StatCard
          label="可关服务"
          value={onCount + " / 6"}
          color={onCount >= 6 ? THEME.green : onCount > 0 ? THEME.amber : THEME.red}
          dot
          roll={statRoll}
          foot={
            "运行 " + onCount + " · 已关闭 " + (6 - onCount) + (degradedCount > 0 ? " · 健康异常 " + degradedCount : "")
          }
        />
        <StatCard
          label="当前套餐"
          value={activePreset ? PRESET_META[activePreset].label : "未设置"}
          color={activePreset ? THEME.blue : THEME.muted}
          foot={
            activePreset
              ? expectedCount + " 个服务期望上线 · 只写期望不启动"
              : "选择套餐后点「应用套餐」，不会自动启动服务"
          }
        />
        <StatCard
          label="期望一致性"
          value={expectedIds === null ? "待设置" : drifts.length === 0 ? "一致" : drifts.length + " 项偏差"}
          color={expectedIds === null ? THEME.muted : drifts.length === 0 ? THEME.green : THEME.amber}
          foot={
            expectedIds === null
              ? "尚未读取到期望状态（config/service_expected.yaml）"
              : drifts.length === 0
                ? "期望与实际一致"
                : drifts
                    .slice(0, 2)
                    .map((view) => view.meta.short + (view.wanted ? " 期望上线未启动" : " 期望关闭仍在运行"))
                    .join(" · ")
          }
        />
        <StatCard
          label="常开底座"
          value={fixedHealthy + " / 3"}
          color={fixedHealthy >= 3 ? THEME.green : fixedHealthy > 0 ? THEME.amber : THEME.red}
          dot
          foot="ingest · grading · portal 固定常开，不计入六开关"
        />
      </div>

      <div className="panel-headline">
        <span className="panel-headline-title">六服务开关</span>
        <span className="panel-headline-extra muted">
          {services === null
            ? "首次探测中…"
            : "运行 " + onCount + " / 6 · 期望上线 " + switchableExpected.length + " 个" + (drifts.length > 0 ? " · " + drifts.length + " 项偏差" : "")}
        </span>
      </div>

      {services === null ? (
        loadError ? (
          <ErrorAlert error={loadError} title="服务状态加载失败" onRetry={() => { void handleRefresh(); }} />
        ) : (
          <div className="mdl-batch">
            <SyncOutlined spin /> 正在首次探测 /api/services…
          </div>
        )
      ) : services.length === 0 ? (
        <EmptyState text="服务注册表返回为空：请检查 /api/services 或 AI-1 服务底座" />
      ) : (
        <div className="mdl-grid">
          {views.map((view, index) => (
            <ServiceCard
              key={view.meta.id}
              meta={view.meta}
              index={index}
              view={view}
              models={view.meta.id === "llm" ? modelCards?.filter((model) => model.service === "llm") : undefined}
              unlocked={unlocked}
              controlLocked={allOff?.running === true || presetApplying}
              arming={arming}
              successFx={successId === view.meta.id}
              failFx={failId === view.meta.id}
              errorText={serviceErrors[view.meta.id] ?? null}
              onToggle={(id, checked) => {
                void handleToggle(id, checked);
              }}
            />
          ))}
        </div>
      )}

      <div className="panel-headline">
        <span className="panel-headline-title">常开底座</span>
        <span className="panel-headline-extra muted">ingest / grading / portal 固定常开，六开关之外（灰置）</span>
      </div>
      <div className="mdl-fixed-row">
        {FIXED_CATALOG.map((item) => (
          <FixedCard key={item.id} item={item} info={fixedInfoOf(item.id)} />
        ))}
      </div>

      <div className="mdl-footnote">
        <span>
          <CheckCircleFilled style={{ color: THEME.green, marginRight: 6 }} />
          {"状态来源 GET /api/services（3 秒轮询，隐藏暂停，锁定态也探测）；开关后跟随 GET /api/services/jobs/{job_id} 真实输出并等待状态收敛。"}
        </span>
        <span>
          <ExclamationCircleFilled style={{ color: THEME.amber, marginRight: 6 }} />
          套餐只写期望（config/service_expected.yaml）不启停；一键全关按依赖反序，失败不阻塞后续。
        </span>
        <span>
          <LockOutlined style={{ color: THEME.muted, marginRight: 6 }} />
          锁定态只读：服务状态自动探测，不展示控制开关。
        </span>
        <span>
          <WarningFilled style={{ color: THEME.amber, marginRight: 6 }} />
          grading 在本页固定常开展示；按合同可关（只存不判），降级请用 wscfctl stop grading。
        </span>
      </div>

      {terminal ? (
        <div className="mdl-term" role="dialog" aria-label="命令终端" data-testid="cmd-terminal">
          <div className="mdl-term-head">
            <span className="mdl-term-led" data-state={terminal.state} aria-hidden="true" />
            <span className="mdl-term-title">{terminal.title}</span>
            <span className="mdl-term-state" data-state={terminal.state}>
              {TERMINAL_STATE_LABEL[terminal.state]}
            </span>
            <Button
              size="small"
              type="text"
              className="mdl-term-close"
              icon={<CloseOutlined />}
              aria-label="关闭命令终端"
              onClick={() => setTerminal(null)}
            />
          </div>
          <pre className="mdl-term-body" ref={terminalRef}>
            {terminal.lines.length > 0 ? terminal.lines.join("\n") : "等待命令输出…"}
          </pre>
          <div className="mdl-term-foot">
            <span>开始 {formatTs(terminal.startedAt)}</span>
            <span>{terminal.endedAt ? "结束 " + formatTs(terminal.endedAt) : "执行中…"}</span>
          </div>
        </div>
      ) : null}

      {unlockFx > 0 ? (
        <div className="mdl-hud" key={unlockFx} aria-hidden="true">
          <span className="mdl-hud-scan" />
          <span className="mdl-hud-frame" />
          <span className="mdl-hud-text">
            <span className="mdl-hud-kicker">LIVE CONTROL</span>
            <span className="mdl-hud-title">UNLOCKED</span>
          </span>
        </div>
      ) : null}

      <Modal
        open={customOpen}
        title="自定义套餐 · 勾选期望上线服务"
        okText="应用自定义套餐"
        cancelText="取消"
        confirmLoading={presetApplying}
        onOk={() => {
          void handleCustomOk();
        }}
        onCancel={() => setCustomOpen(false)}
        okButtonProps={{ className: "mdl-custom-ok" }}
        width={640}
        destroyOnClose
      >
        <div className="mdl-custom-note">
          只写入期望状态（config/service_expected.yaml），不会启动或停止任何服务；ingest / grading 常开自动包含。
        </div>
        <Checkbox.Group
          value={customPick}
          onChange={(values) => setCustomPick(values.map((value) => String(value)))}
          style={{ width: "100%" }}
        >
          <div className="mdl-custom-grid">
            {SERVICE_CATALOG.map((meta) => (
              <Checkbox key={meta.id} value={meta.id}>
                <span>{meta.short} · {meta.name}</span>
                <span className="muted" style={{ marginLeft: 6 }}>{meta.role}</span>
              </Checkbox>
            ))}
          </div>
        </Checkbox.Group>
      </Modal>
    </div>
  );
}
