import { useMemo, useRef, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { App as AntdApp, Button, Progress } from "antd";
import {
  CheckCircleFilled,
  CloseCircleFilled,
  ExclamationCircleFilled,
  ReloadOutlined,
  SyncOutlined,
  ThunderboltOutlined,
} from "@ant-design/icons";
import { MODEL_STATUS_META, THEME, formatTs } from "@wscf/shared";
import type { ModelRuntimeStatus, ModelsStatus } from "@wscf/shared";
import { PageHeader } from "../components/PageHeader";
import { errorMessage, fetchModelsStatus } from "../lib/portal";
import { formatUptime } from "../lib/labels";
import "../styles/models.css";

/**
 * 模型上线页（v2）。
 *
 * 交互约定：
 * - 进入页面不做任何自动请求、不轮询：6 张卡片固定「未上线」（红）。
 * - 点击卡片「上线」：本地播放 1.2s 扫描动画 → 调 GET /api/models/status?force=1 →
 *   该模型 status === "online" 时点亮为绿色「已上线」，否则红色「上线失败」并展示 detail 原因。
 * - 「一键上线」：按目录顺序逐张检测（间隔 320ms），顶部汇总「已上线 n / 6」。
 * - 顶部四块统计首次检测前显示「待检测」，检测成功后展示真实健康 / GPU 数据，可手动「刷新状态」。
 * 所有卡片状态均为页面本地 state，不持久化、不自动变绿。
 */

type CardPhase = "idle" | "checking" | "online" | "failed";

interface ModelMeta {
  code: string;
  name: string;
  role: string;
  location: "center" | "edge";
  port: number | null;
}

interface CardState {
  phase: CardPhase;
  runtime: ModelRuntimeStatus | null;
  detail: string;
  latency: number | null;
  checkedAt: number | null;
}

/** 与 docs/portal-api.md §2 一致的 6 个模型服务目录（只用于默认展示，状态永远来自真实探测）。 */
const MODEL_CATALOG: ModelMeta[] = [
  { code: "llm", name: "Qwen2.5-7B-Instruct-AWQ", role: "大模型研判", location: "center", port: 8000 },
  { code: "asr", name: "SenseVoice-Small", role: "语音转写", location: "center", port: 8080 },
  { code: "emotion", name: "情绪基准线（个人基线偏离）", role: "声学偏离研判 · 内置 DSP", location: "center", port: 8080 },
  { code: "vector", name: "bge-m3", role: "黑话向量检索", location: "center", port: 8080 },
  { code: "kws", name: "sherpa-onnx KWS", role: "关键词唤醒", location: "edge", port: 8765 },
  { code: "aed", name: "PANNs CNN14", role: "声学事件", location: "edge", port: 8765 },
];

const MODEL_COUNT = MODEL_CATALOG.length;
/** 点击后至少播放 1.2 秒扫描动画，避免接口过快时动画一闪而过。 */
const MIN_SCAN_MS = 1200;
/** 一键上线时两张卡之间的间隔。 */
const BATCH_GAP_MS = 320;

const PHASE_META: Record<CardPhase, { label: string; color: string }> = {
  idle: { label: "未上线", color: THEME.red },
  checking: { label: "检测中", color: THEME.blue },
  online: { label: "已上线", color: THEME.green },
  failed: { label: "上线失败", color: THEME.red },
};

function buildInitialCards(): Record<string, CardState> {
  const initial: Record<string, CardState> = {};
  MODEL_CATALOG.forEach((meta) => {
    initial[meta.code] = { phase: "idle", runtime: null, detail: "", latency: null, checkedAt: null };
  });
  return initial;
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    window.setTimeout(resolve, Math.max(0, ms));
  });
}

function failureReason(runtime: ModelRuntimeStatus | null): string {
  if (!runtime) return "接口未返回该模型的状态，请稍后重试";
  const statusLabel = MODEL_STATUS_META[runtime.status]?.zh ?? runtime.status;
  const detail = (runtime.detail || "").trim();
  return detail ? statusLabel + "：" + detail : statusLabel;
}

/* ------------------------------ 顶部统计卡 ------------------------------ */

interface StatCardProps {
  label: string;
  value: ReactNode;
  color: string;
  foot: ReactNode;
  dot?: boolean;
  children?: ReactNode;
}

function StatCard({ label, value, color, foot, dot = false, children }: StatCardProps) {
  return (
    <div className="mdl-stat">
      <span className="mdl-stat-glow" style={{ background: color }} />
      <div className="mdl-stat-label">{label}</div>
      <div className="mdl-stat-value" style={{ color }}>
        {dot ? <span className="mdl-stat-dot" style={{ background: color, boxShadow: "0 0 12px " + color }} /> : null}
        {value}
      </div>
      {children}
      <div className="mdl-stat-foot" title={typeof foot === "string" ? foot : undefined}>
        {foot}
      </div>
    </div>
  );
}

/* ------------------------------ 模型卡片 ------------------------------ */

interface ModelCardProps {
  meta: ModelMeta;
  index: number;
  state: CardState;
  locked: boolean;
  onCheck: (code: string) => void;
}

function ModelCard({ meta, index, state, locked, onCheck }: ModelCardProps) {
  const phaseMeta = PHASE_META[state.phase];
  const runtime = state.runtime;
  const checking = state.phase === "checking";
  const online = state.phase === "online";
  const name = runtime?.name || meta.name;
  const role = runtime?.role || meta.role;
  const location = runtime?.location || meta.location;
  const port = runtime?.port ?? meta.port;
  const locationLabel = location === "center" ? "中心机" : "边缘盒";
  const locationDetail = location === "center" ? "GPU / CPU 推理" : "边缘盒本地推理";

  const action = checking ? (
    <Button size="small" loading disabled>
      检测中
    </Button>
  ) : online ? (
    <Button size="small" icon={<ReloadOutlined />} disabled={locked} onClick={() => onCheck(meta.code)}>
      重新检测
    </Button>
  ) : (
    <Button
      size="small"
      type="primary"
      icon={<ThunderboltOutlined />}
      disabled={locked}
      onClick={() => onCheck(meta.code)}
    >
      {state.phase === "failed" ? "重新上线" : "上线"}
    </Button>
  );

  return (
    <div
      className={"mdl-card mdl-" + state.phase}
      style={{ "--mdl-accent": phaseMeta.color } as CSSProperties}
    >
      {checking ? <span className="mdl-scan" aria-hidden="true" /> : null}
      {checking ? (
        <span className="mdl-progress" aria-hidden="true">
          <span />
        </span>
      ) : null}

      <div className="mdl-card-head">
        <span className="mdl-index">{String(index + 1).padStart(2, "0")}</span>
        <span className="mdl-state" style={{ color: phaseMeta.color }}>
          {checking ? (
            <SyncOutlined spin />
          ) : (
            <span className="mdl-dot" style={{ background: phaseMeta.color, boxShadow: "0 0 10px " + phaseMeta.color }} />
          )}
          {phaseMeta.label}
        </span>
      </div>

      <div className="mdl-name">{name}</div>
      <div className="mdl-role">
        {role} · {locationLabel}
      </div>

      <div className="mdl-tags">
        <span className="mdl-chip">
          {locationLabel} · {locationDetail}
        </span>
        <span className="mdl-chip mdl-chip-mono">端口 {port ?? "-"}</span>
        {online ? (
          <span className="mdl-chip mdl-chip-mono mdl-chip-green">
            延迟 {state.latency === null ? "—" : state.latency + " ms"}
          </span>
        ) : null}
      </div>

      <div className="mdl-detail">
        {state.phase === "idle" ? <span className="muted">尚未检测，点击「上线」开始健康探测</span> : null}
        {checking ? (
          <span className="mdl-checking-text">
            <SyncOutlined spin /> 正在探测服务健康状态，请稍候…
          </span>
        ) : null}
        {online ? (
          <>
            <CheckCircleFilled style={{ color: THEME.green }} />
            <span className="mdl-online-detail">{state.detail || "健康检查通过"}</span>
          </>
        ) : null}
        {state.phase === "failed" ? (
          <>
            <CloseCircleFilled style={{ color: THEME.red }} />
            <span className="mdl-fail-detail">{state.detail || "健康检查未通过"}</span>
          </>
        ) : null}
      </div>

      <div className="mdl-foot">
        <span className="mdl-foot-meta" title={state.checkedAt ? formatTs(state.checkedAt) : undefined}>
          {state.checkedAt ? "检测于 " + formatTs(state.checkedAt, false) : "尚未检测"}
        </span>
        {action}
      </div>
    </div>
  );
}

/* ------------------------------ 页面 ------------------------------ */

export function ModelsPage() {
  const { message } = AntdApp.useApp();
  const [cards, setCards] = useState<Record<string, CardState>>(buildInitialCards);
  const [summary, setSummary] = useState<ModelsStatus | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [batchRunning, setBatchRunning] = useState(false);
  const [batchProgress, setBatchProgress] = useState({ done: 0, online: 0 });
  const [lastBatch, setLastBatch] = useState<{ at: number; online: number } | null>(null);
  const busyRef = useRef<Set<string>>(new Set());
  const batchRef = useRef(false);

  /** 单张卡片检测：最少 1.2s 扫描动画 + force=1 真实探测。 */
  const detectCard = async (code: string): Promise<CardState> => {
    const startedAt = Date.now();
    setCards((prev) => ({ ...prev, [code]: { ...prev[code], phase: "checking", detail: "" } }));

    let next: CardState;
    try {
      const data = await fetchModelsStatus(true);
      setSummary(data);
      const runtime = data.models.find((item) => item.code === code) ?? null;
      await sleep(MIN_SCAN_MS - (Date.now() - startedAt));
      const isOnline = runtime?.status === "online";
      next = {
        phase: isOnline ? "online" : "failed",
        runtime,
        detail: isOnline ? runtime?.detail || "健康检查通过" : failureReason(runtime),
        latency: runtime?.latency_ms ?? null,
        checkedAt: Date.now(),
      };
    } catch (error) {
      await sleep(MIN_SCAN_MS - (Date.now() - startedAt));
      next = {
        phase: "failed",
        runtime: null,
        detail: errorMessage(error),
        latency: null,
        checkedAt: Date.now(),
      };
    }

    setCards((prev) => ({ ...prev, [code]: next }));
    return next;
  };

  const handleCheck = async (code: string) => {
    if (busyRef.current.has(code) || batchRef.current) return;
    busyRef.current.add(code);
    try {
      const result = await detectCard(code);
      const meta = MODEL_CATALOG.find((item) => item.code === code);
      if (result.phase === "online") {
        message.success("模型「" + (meta?.name ?? code) + "」已上线");
      } else if (result.phase === "failed") {
        message.error("模型「" + (meta?.name ?? code) + "」上线失败");
      }
    } finally {
      busyRef.current.delete(code);
    }
  };

  const handleCheckAll = async () => {
    if (batchRef.current) return;
    if (busyRef.current.size > 0) {
      message.info("请等待当前模型检测完成");
      return;
    }
    batchRef.current = true;
    setBatchRunning(true);
    setBatchProgress({ done: 0, online: 0 });
    // 一键上线是一次全量重检：先把所有卡片复位为「未上线」，再逐张点亮。
    setCards(buildInitialCards());

    let online = 0;
    try {
      const activeMetas = MODEL_CATALOG;
      for (let index = 0; index < activeMetas.length; index += 1) {
        const meta = activeMetas[index];
        const result = await detectCard(meta.code);
        if (result.phase === "online") online += 1;
        setBatchProgress({ done: index + 1, online });
        if (index < activeMetas.length - 1) {
          await sleep(BATCH_GAP_MS);
        }
      }
      setLastBatch({ at: Date.now(), online });
      message.success("一键上线完成：已上线 " + online + " / " + activeMetas.length);
    } finally {
      setBatchRunning(false);
      batchRef.current = false;
    }
  };

  const handleRefresh = async () => {
    if (refreshing || batchRunning) return;
    setRefreshing(true);
    try {
      const data = await fetchModelsStatus(true);
      setSummary(data);
      message.success("模型服务状态已刷新");
    } catch (error) {
      message.error(errorMessage(error));
    } finally {
      setRefreshing(false);
    }
  };

  const checkingCount = useMemo(
    () => MODEL_CATALOG.filter((meta) => cards[meta.code]?.phase === "checking").length,
    [cards],
  );
  const onlineCount = useMemo(
    () => MODEL_CATALOG.filter((meta) => cards[meta.code]?.phase === "online").length,
    [cards],
  );
  const checkedCount = useMemo(
    () =>
      MODEL_CATALOG.filter((meta) => {
        const phase = cards[meta.code]?.phase;
        return phase === "online" || phase === "failed";
      }).length,
    [cards],
  );

  const detected = summary !== null;
  const locked = batchRunning || checkingCount > 0;
  const center = summary?.center ?? null;
  const edge = summary?.edge ?? null;
  const gpu = summary?.gpu ?? null;
  const gpuPercent = gpu && gpu.total_mib > 0 ? Math.min(100, Math.round((gpu.used_mib / gpu.total_mib) * 100)) : 0;
  const gpuName = gpu ? gpu.name.replace(/^NVIDIA\s+/i, "").replace(/^GeForce\s+/i, "") : "";

  const overall = useMemo(() => {
    if (!detected) {
      return { value: "待检测", color: THEME.muted, foot: "尚未健康探测，点击任意卡片「上线」开始" };
    }
    if (onlineCount >= MODEL_COUNT) {
      return { value: "全部上线", color: THEME.green, foot: "已上线 " + onlineCount + " / " + MODEL_COUNT + " 个模型服务" };
    }
    if (onlineCount > 0) {
      return {
        value: "已上线 " + onlineCount + "/" + MODEL_COUNT,
        color: THEME.amber,
        foot: "已检测 " + checkedCount + " / " + MODEL_COUNT + " 个模型服务",
      };
    }
    return {
      value: "全部未上线",
      color: THEME.red,
      foot: "已检测 " + checkedCount + " / " + MODEL_COUNT + " 个模型服务",
    };
  }, [detected, onlineCount, checkedCount]);

  const batchPercent = Math.round((batchProgress.done / MODEL_COUNT) * 100);

  const header = (
    <PageHeader
      title="模型上线状态"
      subtitle={
        <>
          <span>
            {summary ? "最近检测 " + formatTs(summary.generated_at) : "默认全部未上线，等待手动检测"}
          </span>
          <span>检测方式：点击卡片「上线」或使用「一键上线」，不做自动轮询</span>
          {batchRunning ? (
            <span className="mdl-running">
              <SyncOutlined spin /> 正在依次检测 {batchProgress.done}/{MODEL_COUNT}
            </span>
          ) : null}
        </>
      }
      extra={
        <div className="mdl-header-actions">
          <Button
            type="primary"
            icon={<ThunderboltOutlined />}
            loading={batchRunning}
            disabled={!batchRunning && checkingCount > 0}
            onClick={() => {
              void handleCheckAll();
            }}
          >
            {batchRunning ? "一键上线 " + batchProgress.done + "/" + MODEL_COUNT : "一键上线"}
          </Button>
          <Button
            icon={<ReloadOutlined />}
            loading={refreshing}
            disabled={batchRunning}
            title="重新拉取中心机 / 边缘盒 / GPU 状态"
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

      <div className={"mdl-batch" + (batchRunning ? " is-running" : lastBatch ? " is-done" : "")}>
        {batchRunning ? (
          <>
            <span className="mdl-batch-strong">
              <SyncOutlined spin /> 一键上线进行中
            </span>
            <span>
              已上线 <strong className="mdl-batch-strong">{batchProgress.online}</strong> / {MODEL_COUNT}
            </span>
            <span className="mdl-batch-track">
              <span className="mdl-batch-fill" style={{ width: batchPercent + "%" }} />
            </span>
            <span className="mdl-batch-time">
              检测进度 {batchProgress.done}/{MODEL_COUNT}
            </span>
          </>
        ) : lastBatch ? (
          <>
            <CheckCircleFilled style={{ color: THEME.green }} />
            <span>
              上次一键上线：已上线 <strong className="mdl-batch-strong">{lastBatch.online}</strong> / {MODEL_COUNT}
            </span>
            <span className="mdl-batch-time">{formatTs(lastBatch.at)}</span>
          </>
        ) : (
          <>
            <ExclamationCircleFilled style={{ color: THEME.amber }} />
            <span>{MODEL_COUNT} 个模型服务默认均未上线；点击卡片「上线」逐个检测，或使用「一键上线」按顺序检测全部。</span>
          </>
        )}
      </div>

      <div className="mdl-summary">
        <StatCard label="整体状态" value={overall.value} color={overall.color} dot foot={overall.foot} />
        <StatCard
          label="中心机服务"
          value={!detected ? "待检测" : center?.healthy ? "健康" : "异常"}
          color={!detected ? THEME.muted : center?.healthy ? THEME.green : THEME.red}
          dot={detected}
          foot={
            !detected
              ? "点击「上线」后展示"
              : center
                ? center.healthy
                  ? (center.version ? "v" + center.version + " · " : "") + "运行 " + formatUptime(center.uptime_s)
                  : "健康检查未通过"
                : "尚未探测"
          }
        >
          {detected && center && !center.healthy && center.error ? (
            <div className="mdl-stat-error">{center.error}</div>
          ) : null}
        </StatCard>
        <StatCard
          label="边缘盒服务"
          value={!detected ? "待检测" : edge?.healthy ? "健康" : "异常"}
          color={!detected ? THEME.muted : edge?.healthy ? THEME.green : THEME.red}
          dot={detected}
          foot={
            !detected
              ? "点击「上线」后展示"
              : edge
                ? edge.healthy
                  ? "运行 " + formatUptime(edge.uptime_s)
                  : "健康检查未通过"
                : "尚未探测"
          }
        >
          {detected && edge && !edge.healthy && edge.error ? <div className="mdl-stat-error">{edge.error}</div> : null}
        </StatCard>
        <StatCard
          label="GPU 显存"
          value={!detected ? "待检测" : gpu ? gpuPercent + "%" : "不可用"}
          color={!detected ? THEME.muted : gpu ? THEME.text : THEME.red}
          foot={
            !detected
              ? "点击「上线」后展示"
              : gpu
                ? gpuName + " · " + gpu.used_mib + " / " + gpu.total_mib + " MiB · " + gpu.util + "% 利用率"
                : "nvidia-smi 不可用"
          }
        >
          {detected && gpu ? (
            <Progress
              percent={gpuPercent}
              showInfo={false}
              strokeColor={{ "0%": THEME.blue, "100%": THEME.green }}
              trailColor="rgba(36, 50, 71, 0.65)"
              className="mdl-gpu-progress"
            />
          ) : null}
        </StatCard>
      </div>

      <div className="panel-headline">
        <span className="panel-headline-title">模型服务</span>
        <span className="panel-headline-extra">
          {batchRunning ? (
            <span className="mdl-running">
              <SyncOutlined spin /> 逐个检测中 {batchProgress.done}/{MODEL_COUNT}
            </span>
          ) : checkingCount > 0 ? (
            <span className="mdl-running">
              <SyncOutlined spin /> 正在检测模型服务
            </span>
          ) : detected ? (
            <span className="muted">
              <CheckCircleFilled style={{ color: THEME.green, marginRight: 6 }} />
              已检测 {checkedCount} / {MODEL_COUNT}，状态仅由手动检测更新
            </span>
          ) : (
            <span className="muted">全部未上线 · 等待手动检测</span>
          )}
        </span>
      </div>

      <div className="mdl-grid">
        {MODEL_CATALOG.map((meta, index) => (
          <ModelCard
            key={meta.code}
            meta={meta}
            index={index}
            state={cards[meta.code]}
            locked={locked}
            onCheck={(code) => {
              void handleCheck(code);
            }}
          />
        ))}
      </div>

      <div className="mdl-footnote">
        <span>
          <ExclamationCircleFilled style={{ color: THEME.amber, marginRight: 6 }} />
          状态来源：中心机 /v1/health、边缘盒 /health、nvidia-smi；点击检测带 force=1 跳过后端 3 秒缓存。
        </span>
        <span>
          <CloseCircleFilled style={{ color: THEME.red, marginRight: 6 }} />
          上线失败时请检查对应服务进程、端口占用与网络连通性，可点击「重新上线」重试。
        </span>
      </div>
    </div>
  );
}
