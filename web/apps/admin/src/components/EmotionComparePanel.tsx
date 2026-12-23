import { useEffect, useMemo, useRef, useState } from "react";
import { Alert, App as AntdApp, Button, Popconfirm, Select, Spin, Tag, Tooltip } from "antd";
import {
  InfoCircleOutlined,
  ReloadOutlined,
  SoundOutlined,
  WarningOutlined,
} from "@ant-design/icons";
import { useQuery } from "@tanstack/react-query";
import { deviationMeta, qualityLabel } from "../lib/labels";
import { errorMessage } from "../lib/portal";
import {
  TEMP_BASELINE_MIN_SAMPLES,
  compareEmotionMessage,
  findContrastMessage,
  fetchEmotionProfiles,
  fetchRecentVoice,
  fetchTempBaselines,
  isRouteMissing,
  loadTempBaseline,
  resetTempBaselines,
} from "../lib/voiceApi";
import type {
  EmotionCompareResponse,
  EmotionCompareResult,
  EmotionProfileItem,
  EmotionRange,
  EmotionRanges,
  EmotionSlot,
  EmotionVoiceItem,
  TempBaselineSnapshot,
} from "../lib/voiceApi";

/**
 * 双人对照面板（8501 /voice →「双人对照」页签）。
 *
 * 现场演示流程：A / B 各选一条已有档案（sy_data/emotion_demo/profiles）→ 载入临时基线 →
 * 选一段档案样本 → 同一段声音分别按两条基线打分。全程不录音，结果可复现。
 * 临时基线只存在后端进程内存，不写库，关闭或重置即清。
 *
 * 接口：/api/emotion/profiles、/temp-baselines/{slot}/load、/compare-sample、
 * /temp-baselines（GET）、/temp-baselines/reset（契约见 lib/voiceApi.ts）。
 */

export interface EmotionComparePanelProps {
  /** root / leader 才可调用接口；只读账号仅展示说明。 */
  canWrite: boolean;
}

const SLOTS: EmotionSlot[] = ["A", "B"];

interface SlotMeta {
  /** 卡片标题（固定文案，投屏时直接念）。 */
  title: string;
  /** 标题下的一句副说明。 */
  caption: string;
  className: string;
}

const SLOT_META: Record<EmotionSlot, SlotMeta> = {
  A: { title: "A 基线 · 采集", caption: "档案：采集本人", className: "is-a" },
  B: { title: "B 基线 · 系统", caption: "档案：系统工程师", className: "is-b" },
};

interface RangeMeta {
  key: keyof EmotionRanges;
  label: string;
  dim: string;
  unit: string;
}

const RANGE_META: RangeMeta[] = [
  { key: "f0_median", label: "音高", dim: "f0_median", unit: "Hz" },
  { key: "f0_iqr", label: "起伏", dim: "f0_iqr", unit: "Hz" },
  { key: "rms_db_mean", label: "音量", dim: "rms_db_mean", unit: "dB" },
];

interface SlotView {
  sampleCount: number;
  quality: string;
  /** true = 已载入基线（可参与比对）。 */
  built: boolean;
  /** 已载入的档案名；空串表示未选档案。 */
  source: string;
  ranges: EmotionRanges | null;
}

const EMPTY_SLOT_VIEW: SlotView = { sampleCount: 0, quality: "", built: false, source: "", ranges: null };

function initialSlotViews(): Record<EmotionSlot, SlotView> {
  return { A: { ...EMPTY_SLOT_VIEW }, B: { ...EMPTY_SLOT_VIEW } };
}

function toSlotView(snapshot: TempBaselineSnapshot): SlotView {
  return {
    sampleCount: snapshot.sample_count,
    quality: snapshot.quality,
    built: snapshot.usable,
    source: snapshot.source ?? "",
    ranges: snapshot.ranges,
  };
}

/** 双人对照接口未上线时给出更明确的前端提示。 */
function failText(error: unknown): string {
  if (isRouteMissing(error)) return "后端双人对照接口未就绪（/api/emotion/* 尚未上线）";
  return errorMessage(error);
}

/** Unix 毫秒 -> HH:mm:ss（消息下拉展示用）。 */
function formatClock(ts: number | null | undefined): string {
  if (!ts) return "--:--";
  const date = new Date(ts);
  const pad = (value: number): string => String(value).padStart(2, "0");
  return pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
}

interface QualityView {
  text: string;
  color: string;
  hint: string;
}

function slotQualityView(view: SlotView): QualityView {
  if (!view.source) {
    return { text: "未选档案", color: "default", hint: "从下拉中选择一条质量 ok 的声线档案" };
  }
  if (view.quality === "ok") {
    return { text: "已载入", color: "success", hint: "档案质量 ok，可直接参与比对" };
  }
  return {
    text: qualityLabel(view.quality),
    color: "warning",
    hint: "档案样本偏少，建议换一条质量 ok 的档案",
  };
}

/** 统一 1 位小数；方向值按需补正号。 */
function formatFixed(value: number | null | undefined, signed = false): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  const text = value.toFixed(1);
  return signed && value > 0 ? "+" + text : text;
}

interface RangeGeometry {
  lowPct: number;
  highPct: number;
  medianPct: number;
}

/** 把 low/median/high 映射到 0~100 的轨道百分比（两端各留 30% 余量）。 */
function rangeGeometry(range: EmotionRange | null | undefined): RangeGeometry | null {
  if (!range) return null;
  const values = [range.low, range.high, range.median].filter(
    (value): value is number => typeof value === "number" && Number.isFinite(value),
  );
  if (values.length < 2) return null;
  const low = Math.min(...values);
  const high = Math.max(...values);
  const rawSpan = high - low;
  const pad = rawSpan > 0 ? rawSpan * 0.3 : Math.max(Math.abs(high) * 0.05, 1);
  const domainLow = low - pad;
  const domainSpan = high + pad - domainLow || 1;
  const clamp = (value: number): number =>
    Math.min(100, Math.max(0, ((value - domainLow) / domainSpan) * 100));
  return {
    lowPct: clamp(Math.min(range.low ?? low, range.high ?? high)),
    highPct: clamp(Math.max(range.low ?? low, range.high ?? high)),
    medianPct: clamp(range.median ?? (low + high) / 2),
  };
}

function RangeBar({ meta, range }: { meta: RangeMeta; range: EmotionRange | undefined }) {
  const geometry = rangeGeometry(range);
  return (
    <div className="voice-cmp-range">
      <div className="voice-cmp-range-head">
        <span className="voice-cmp-range-name">
          {meta.label}
          <em>{meta.dim}</em>
        </span>
        {range && geometry ? (
          <span className="voice-cmp-range-nums">
            <span className="voice-cmp-range-median">
              <em>中位</em>
              <b>{formatFixed(range.median)}</b>
            </span>
            <span className="voice-cmp-range-span">
              {formatFixed(range.low)} ~ {formatFixed(range.high)} {meta.unit}
            </span>
          </span>
        ) : (
          <span className="voice-cmp-range-placeholder">未载入</span>
        )}
      </div>
      <div className={"voice-cmp-range-track" + (geometry ? "" : " is-empty")}>
        {geometry ? (
          <>
            <span
              className="voice-cmp-range-zone"
              style={{ left: geometry.lowPct + "%", width: Math.max(geometry.highPct - geometry.lowPct, 1.5) + "%" }}
            />
            <span className="voice-cmp-range-mid" style={{ left: geometry.medianPct + "%" }} />
          </>
        ) : null}
      </div>
    </div>
  );
}

interface SlotCardProps {
  slot: EmotionSlot;
  view: SlotView;
  canWrite: boolean;
  /** 任一槽位正在载入 / 比对 / 重置时为 true。 */
  busy: boolean;
  loading: boolean;
  profiles: EmotionProfileItem[];
  onLoad: (slot: EmotionSlot, profile: string) => void;
}

function SlotCard({ slot, view, canWrite, busy, loading, profiles, onLoad }: SlotCardProps) {
  const meta = SLOT_META[slot];
  const quality = slotQualityView(view);
  const options = profiles.map((item) => ({
    value: item.name,
    label:
      item.name +
      "（" +
      (item.quality === "ok" ? "质量 ok" : item.quality === "insufficient" ? "样本偏少" : "无基线") +
      " · " +
      item.samples +
      " 段）",
    disabled: item.quality !== "ok",
  }));

  return (
    <div className={"voice-cmp-card " + meta.className}>
      <div className="voice-cmp-card-head">
        <span className="voice-cmp-slot">{slot}</span>
        <span className="voice-cmp-title">
          {meta.title}
          <em>{meta.caption}</em>
        </span>
        <Tooltip title={quality.hint}>
          <Tag className="voice-cmp-quality" color={quality.color}>
            {quality.text}
          </Tag>
        </Tooltip>
      </div>

      <div className="voice-cmp-select">
        <Select
          showSearch
          allowClear
          placeholder={profiles.length ? "选择对照档案（不录音）" : "暂无可用档案"}
          value={view.source || undefined}
          options={options}
          disabled={!canWrite || busy || loading || options.length === 0}
          loading={loading}
          onChange={(value) => {
            if (value) onLoad(slot, value);
          }}
          style={{ width: "100%" }}
        />
      </div>

      {view.source ? (
        <div className="voice-cmp-hint">
          已载入档案「{view.source}」：基线区间为正常波动范围（中位 ± 2 倍稳健尺度），可直接参与比对。
        </div>
      ) : (
        <div className="voice-cmp-hint is-warn">请选择一条质量 ok 的档案作为 {slot} 基线。</div>
      )}

      <div className="voice-cmp-ranges">
        <div className="voice-cmp-ranges-title">
          基线区间
          <span>中位 · 正常区间（low ~ high）</span>
        </div>
        {RANGE_META.map((item) => (
          <RangeBar key={item.key} meta={item} range={view.ranges?.[item.key]} />
        ))}
      </div>
    </div>
  );
}


interface CompareResultCardProps {
  slot: EmotionSlot;
  result: EmotionCompareResult | undefined;
}

interface LabelPalette {
  color: string;
  bg: string;
  border: string;
}

/** 结论标签配色：正常绿 / 亢奋橙 / 低落蓝 / 未评估灰（复用 labels.ts 的三态色板）。 */
function labelPalette(label: string): LabelPalette {
  const meta = deviationMeta(label);
  if (meta) return { color: meta.color, bg: meta.bg, border: meta.border };
  return { color: "#93a7c2", bg: "rgba(147, 167, 194, 0.12)", border: "rgba(147, 167, 194, 0.4)" };
}

interface LevelMeta {
  text: string;
  color: string;
}

function levelMeta(level: string | null | undefined): LevelMeta {
  switch ((level || "").trim()) {
    case "alarm":
      return { text: "告警", color: "red" };
    case "warn":
      return { text: "关注", color: "orange" };
    case "normal":
      return { text: "平稳", color: "green" };
    default:
      return { text: "-", color: "default" };
  }
}

function CompareResultCard({ slot, result }: CompareResultCardProps) {
  const meta = SLOT_META[slot];
  const label = result?.label.trim() || "未评估";
  const palette = labelPalette(label);
  const level = levelMeta(result?.level);
  const missing = !result || result.quality === "missing";

  return (
    <div className={"voice-cmp-result " + meta.className}>
      <div className="voice-cmp-result-head">
        <span className="voice-cmp-slot">{slot}</span>
        <span className="voice-cmp-result-title">{meta.title}</span>
        <span
          className="voice-cmp-label"
          style={{ color: palette.color, backgroundColor: palette.bg, borderColor: palette.border }}
        >
          {label}
        </span>
      </div>

      <div className="voice-cmp-result-metrics">
        <div className="voice-cmp-metric">
          <span className="voice-cmp-metric-k">偏离值</span>
          <span className="voice-cmp-metric-v">{formatFixed(result?.deviation)}</span>
        </div>
        <div className="voice-cmp-metric">
          <span className="voice-cmp-metric-k">方向</span>
          <span className="voice-cmp-metric-v">{formatFixed(result?.direction, true)}</span>
        </div>
        <div className="voice-cmp-metric">
          <span className="voice-cmp-metric-k">级别</span>
          <span className="voice-cmp-metric-v is-small">{level.text}</span>
        </div>
      </div>

      <div className="voice-cmp-result-foot">
        {missing ? (
          <Tag color="default">基线缺失</Tag>
        ) : (
          <Tag color={result?.quality === "ok" ? "green" : "orange"}>
            {result?.quality || "未知"}
          </Tag>
        )}
        <span className="voice-cmp-result-note">
          {missing ? "该槽位未生成基线，结论为未评估" : "同一句录音，按 " + slot + " 基线评分"}
        </span>
      </div>
    </div>
  );
}

export function EmotionComparePanel({ canWrite }: EmotionComparePanelProps) {
  const { message } = AntdApp.useApp();
  const [slots, setSlots] = useState<Record<EmotionSlot, SlotView>>(initialSlotViews);
  const [loadingSlot, setLoadingSlot] = useState<EmotionSlot | null>(null);
  const [comparing, setComparing] = useState(false);
  const [autoPicking, setAutoPicking] = useState(false);
  const [probeMessage, setProbeMessage] = useState<number | null>(null);
  const [resetting, setResetting] = useState(false);
  const [compareResult, setCompareResult] = useState<EmotionCompareResponse | null>(null);
  /** 本会话一旦产生过现场操作，就不再让初始 GET 的旧快照覆盖本地状态。 */
  const touchedRef = useRef(false);

  const busy = loadingSlot !== null || comparing || resetting;

  const profilesQuery = useQuery({
    queryKey: ["emotion", "profiles"],
    queryFn: ({ signal }) => fetchEmotionProfiles(signal),
    enabled: canWrite,
    retry: false,
    staleTime: 60_000,
  });
  const profiles = profilesQuery.data ?? [];

  const voiceQuery = useQuery({
    queryKey: ["emotion", "recent-voice"],
    queryFn: ({ signal }) => fetchRecentVoice(20, signal),
    enabled: canWrite,
    retry: false,
    refetchOnWindowFocus: false,
    staleTime: 15_000,
  });
  const voiceItems: EmotionVoiceItem[] = (voiceQuery.data ?? []).filter((item) => item.has_audio);

  useEffect(() => {
    if (probeMessage === null && voiceItems.length > 0) {
      setProbeMessage(voiceItems[0].message_id);
    }
  }, [voiceItems, probeMessage]);

  const baselinesQuery = useQuery({
    queryKey: ["emotion", "temp-baselines"],
    queryFn: ({ signal }) => fetchTempBaselines(signal),
    enabled: canWrite,
    retry: false,
    staleTime: Infinity,
  });

  useEffect(() => {
    const data = baselinesQuery.data;
    if (!data || touchedRef.current) return;
    setSlots((previous) => {
      const next: Record<EmotionSlot, SlotView> = { ...previous };
      for (const slot of SLOTS) {
        const remote = data.slots[slot];
        if (remote) next[slot] = toSlotView(remote);
      }
      return next;
    });
  }, [baselinesQuery.data]);

  const bothBuilt = slots.A.built && slots.B.built;

  const resultBySlot = useMemo(() => {
    const map: Partial<Record<EmotionSlot, EmotionCompareResult>> = {};
    for (const item of compareResult?.results ?? []) map[item.slot] = item;
    return map;
  }, [compareResult]);

  const labelA = resultBySlot.A?.label.trim() ?? "";
  const labelB = resultBySlot.B?.label.trim() ?? "";
  const conflicting = Boolean(labelA && labelB && labelA !== labelB);

  const updateSlot = (slot: EmotionSlot, next: SlotView) => {
    setSlots((previous) => {
      const draft: Record<EmotionSlot, SlotView> = { ...previous };
      draft[slot] = next;
      return draft;
    });
  };

  const handleLoad = async (slot: EmotionSlot, profile: string) => {
    if (!canWrite || busy) return;
    setLoadingSlot(slot);
    setCompareResult(null);
    try {
      const snapshot = await loadTempBaseline(slot, profile);
      touchedRef.current = true;
      setSlots((previous) => ({ ...previous, [slot]: toSlotView(snapshot) }));
      message.success(slot + " 基线已载入档案「" + profile + "」");
    } catch (error) {
      message.error(failText(error));
    } finally {
      setLoadingSlot(null);
    }
  };

  const handleCompare = async () => {
    if (!canWrite || busy || !bothBuilt || probeMessage === null) return;
    setComparing(true);
    try {
      const result = await compareEmotionMessage(probeMessage);
      touchedRef.current = true;
      setCompareResult(result);
      if (result.results.length === 0) {
        message.warning("后端没有返回比对结论，请稍后重试");
      } else {
        const summary = result.results
          .map((item) => item.slot + " " + (item.label || "未评估"))
          .join(" · ");
        message.success("比对完成：" + summary);
      }
    } catch (error) {
      message.error(failText(error));
    } finally {
      setComparing(false);
    }
  };

  /** 一键演示：自动挑一条「A 正常、B 偏离」的实时消息并直接出结果。 */
  const handleAutoContrast = async () => {
    if (!canWrite || busy || !bothBuilt) return;
    setAutoPicking(true);
    try {
      const result = await findContrastMessage(12);
      touchedRef.current = true;
      setProbeMessage(result.message_id || null);
      setCompareResult({ results: result.results, ranges: result.ranges, warning: result.warning });
      const summary = result.results
        .map((item) => item.slot + " " + (item.label || "未评估"))
        .join(" · ");
      message.success("已挑到对比最明显的一条：" + summary);
    } catch (error) {
      message.error(failText(error));
    } finally {
      setAutoPicking(false);
    }
  };

  const handleReset = async () => {
    if (!canWrite || busy) return;
    setResetting(true);
    try {
      await resetTempBaselines();
      touchedRef.current = true;
      setSlots(initialSlotViews());
      setCompareResult(null);
      message.success("已重置本次对照：A / B 两条临时基线已清空");
    } catch (error) {
      message.error(failText(error));
    } finally {
      setResetting(false);
    }
  };

  return (
    <div className="voice-cmp">
      <div className="voice-cmp-note">
        <InfoCircleOutlined />
        <span>
          <strong>选两条档案做对照，不录音、不写库，关闭即清。</strong>
          A / B 基线分别取自已有声线档案（各不少于 {TEMP_BASELINE_MIN_SAMPLES} 段样本），
          再用同一段档案样本各评一次，展示「同一句话，基线不同，结论相反」。
        </span>
        {canWrite && baselinesQuery.isLoading ? (
          <span className="voice-cmp-note-loading">
            <Spin size="small" /> 读取临时基线…
          </span>
        ) : null}
      </div>

      {!canWrite ? (
        <Alert
          type="warning"
          showIcon
          message="当前账号只读"
          description="双人对照需要系统管理员（root）或带班领导（leader）登录后操作。"
        />
      ) : null}

      {canWrite && baselinesQuery.isError ? (
        <Alert
          type="warning"
          showIcon
          message="临时基线状态读取失败"
          description={failText(baselinesQuery.error) + "；可直接现场录制，接口恢复后即可用。"}
          action={
            <Button
              size="small"
              onClick={() => {
                void baselinesQuery.refetch();
              }}
            >
              重试
            </Button>
          }
        />
      ) : null}

      <div className="voice-cmp-grid">
        {SLOTS.map((slot) => (
          <SlotCard
            key={slot}
            slot={slot}
            view={slots[slot]}
            canWrite={canWrite}
            busy={busy}
            loading={loadingSlot === slot || profilesQuery.isLoading}
            profiles={profiles}
            onLoad={(value, profile) => {
              void handleLoad(value, profile);
            }}
          />
        ))}
      </div>

      <div className="voice-cmp-compare">
        <div className="voice-cmp-probe">
          <Select
            showSearch
            placeholder={voiceItems.length ? "选一条实时消息（带音频）" : "暂无带音频的消息"}
            value={probeMessage ?? undefined}
            options={voiceItems.map((item) => ({
              value: item.message_id,
              label:
                formatClock(item.ts) +
                " · " +
                (item.text.length > 22 ? item.text.slice(0, 22) + "…" : item.text || "（无转写）"),
            }))}
            disabled={!canWrite || busy || voiceItems.length === 0}
            loading={voiceQuery.isLoading}
            onChange={(value) => {
              setProbeMessage(typeof value === "number" ? value : null);
              setCompareResult(null);
            }}
            style={{ minWidth: 320 }}
          />
          <Button
            className="voice-cmp-compare-btn"
            type="primary"
            size="large"
            icon={<SoundOutlined />}
            loading={comparing}
            disabled={!canWrite || !bothBuilt || busy || probeMessage === null}
            onClick={() => {
              void handleCompare();
            }}
          >
            {comparing ? "比对中…" : "开始比对"}
          </Button>
          <Button
            size="large"
            loading={autoPicking}
            disabled={!canWrite || !bothBuilt || busy}
            onClick={() => {
              void handleAutoContrast();
            }}
            title="自动挑一条「A 正常、B 偏离」的真实对话"
          >
            {autoPicking ? "挑选中…" : "一键演对比"}
          </Button>
        </div>
        <div className="voice-cmp-compare-hint">
          {!canWrite
            ? "只读账号不可操作"
            : bothBuilt
              ? "选最近一条真实对话录音，分别按 A / B 基线评分；不重录、不改动原消息。"
              : "先为 A、B 各选一条档案，再选一条实时消息做比对。"}
        </div>
      </div>

      {compareResult ? (
        <div className="voice-cmp-results">
          <div className="voice-cmp-results-head">
            <span className="voice-cmp-results-title">
              <SoundOutlined /> 比对结果
            </span>
            <span className="voice-cmp-results-hint">同一段录音 · 两条临时基线</span>
          </div>

          {compareResult.warning ? (
            <div className="voice-cmp-warning">
              该段录音{compareResult.warning}，结果仅供参考（建议靠近节点、降低音量重说）。
            </div>
          ) : null}

          {conflicting ? (
            <div className="voice-cmp-conflict">
              <WarningOutlined />
              <span>同一句话，基线不同，结论相反</span>
              <em>
                {labelA} vs {labelB}
              </em>
            </div>
          ) : null}

          <div className="voice-cmp-results-grid">
            {SLOTS.map((slot) => (
              <CompareResultCard key={slot} slot={slot} result={resultBySlot[slot]} />
            ))}
          </div>
        </div>
      ) : null}

      <div className="voice-cmp-footer">
        <span className="voice-cmp-footer-hint">
          临时基线仅存于后端进程内存，不写库、不覆盖设备正式基线；重置或服务重启即清空。
        </span>
        <Popconfirm
          title="重置本次对照"
          description="将清空 A / B 两条临时基线与本次比对结果（不写库），确认继续？"
          okText="重置"
          cancelText="取消"
          okButtonProps={{ danger: true }}
          disabled={!canWrite || busy}
          onConfirm={() => {
            void handleReset();
          }}
        >
          <Button danger icon={<ReloadOutlined />} loading={resetting} disabled={!canWrite || busy}>
            重置本次对照
          </Button>
        </Popconfirm>
      </div>
    </div>
  );
}
