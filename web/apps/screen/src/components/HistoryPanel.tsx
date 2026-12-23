import { apiGet } from "@wscf/shared";
import type { Level } from "@wscf/shared";
import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { describeApiError } from "../lib/apiError";
import { audioUrl, describeAudioPlaybackError } from "../lib/audio";
import { SingleAudioPlayer, type AudioElementLike } from "../lib/audioPlayer";
import { riskDirViewsFromArrays, riskMetaOf } from "../lib/clues";
import {
  CAPABILITY_HINTS,
  CAPABILITY_KEYS,
  isCapabilityOff,
  type CapabilityMap,
} from "../lib/degradation";
import { readConfidencePercent, semanticLabelZh } from "../lib/explain";
import { predictFineEmotion } from "../lib/fineEmotion";
import { FineEmotionTag } from "./FineEmotionTag";
import {
  HISTORY_EXPORT_LIMIT,
  HISTORY_PAGE_SIZE,
  HISTORY_RISK_LABELS,
  HISTORY_RULES_ONLY_LABEL,
  HISTORY_STATUS_OPTIONS,
  HISTORY_TABS,
  buildHistoryPath,
  dateInputValue,
  defaultHistoryFilters,
  emptyHistorySummary,
  exportHistoryCsv,
  formatHistoryTime,
  historyRiskLabel,
  historyStatusLabel,
  parseDateInput,
  parseHistoryClues,
  parseHistoryMessages,
  parseHistoryRules,
  type HistoryClueRow,
  type HistoryCluesData,
  type HistoryFilters,
  type HistoryMessagesData,
  type HistoryRulesData,
  type HistorySampleRow,
  type HistorySummary,
  type HistoryTab,
} from "../lib/history";
import type { TreeArea } from "../lib/screenTree";

interface Props {
  /** 左树监区/监室（用于筛选联动）；接口失败时为空数组也能用。 */
  tree: readonly TreeArea[];
  /** AI-6 能力开关（null = 旧后端未知，不隐藏、不标注）。 */
  capabilities: CapabilityMap | null;
  onClose: () => void;
}

const LEVELS: Level[] = [1, 2, 3];
const RISK_OPTIONS: ReadonlyArray<{ value: string | null; label: string }> = [
  { value: null, label: "全部风险" },
  ...Object.entries(HISTORY_RISK_LABELS).map(([value, label]) => ({ value, label })),
];

const EVIDENCE_STRENGTH_LABELS: Record<string, string> = {
  high: "高",
  medium: "中",
  low: "低",
  unknown: "未标注",
};

function isAbort(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

/**
 * 历史记录全屏页（值班复盘）：
 * 三 tab（线索判级 / 消息 / 规则命中）+ 共用筛选 + 汇总 + 分页 + CSV 导出 + 返回。
 * 历史接口未就绪时只显示空态/错误提示，不影响大屏三区；规则命中从 explain 只读聚合（后端）。
 */
export function HistoryPanel({ tree, capabilities, onClose }: Props) {
  const [tab, setTab] = useState<HistoryTab>("clues");
  const [draft, setDraft] = useState<HistoryFilters>(() => defaultHistoryFilters());
  const [applied, setApplied] = useState<HistoryFilters>(() => defaultHistoryFilters());
  const [page, setPage] = useState(1);
  const [clues, setClues] = useState<HistoryCluesData | null>(null);
  const [messages, setMessages] = useState<HistoryMessagesData | null>(null);
  const [rules, setRules] = useState<HistoryRulesData | null>(null);
  const [summary, setSummary] = useState<HistorySummary>(() => emptyHistorySummary());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [formError, setFormError] = useState<string | null>(null);
  const [expandedClueId, setExpandedClueId] = useState<string | null>(null);
  const [selectedRuleKey, setSelectedRuleKey] = useState<string | null>(null);
  const [focusClueId, setFocusClueId] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [exportMessage, setExportMessage] = useState<string | null>(null);
  /** 8502 历史回听：展开线索详情里的“回听音频”（单 Audio 实例；仅 audio_available 显示）。 */
  const [playingClueId, setPlayingClueId] = useState<string | null>(null);
  const [audioError, setAudioError] = useState<{ key: string; text: string } | null>(null);
  /** 隐藏挂载点：把 new Audio() 的单实例挂进来（脱离 DOM 也能播；挂载后播放态可观测）。 */
  const audioHostRef = useRef<HTMLDivElement | null>(null);
  const playerRef = useRef<SingleAudioPlayer<string> | null>(null);
  if (playerRef.current === null) {
    playerRef.current = new SingleAudioPlayer<string>({
      createAudio: () => {
        const audio = new Audio();
        try {
          audioHostRef.current?.appendChild(audio);
        } catch {
          /* 保持脱离 DOM 的单实例（不影响播放） */
        }
        return audio as unknown as AudioElementLike;
      },
      resolveError: (clueId) => describeAudioPlaybackError(clueId),
      onChange: (key, failure) => {
        setPlayingClueId(key);
        setAudioError(failure ? { key: failure.key, text: failure.text } : null);
      },
    });
  }
  /**
   * AI-6 降级：能力明确关闭时隐藏对应列 / 改写说明；
   * unknown（null = 旧后端）不隐藏、不标注。
   */
  const emotionOff = isCapabilityOff(capabilities, "emotion");
  const acousticOff = isCapabilityOff(capabilities, "acoustic");
  const llmOff = isCapabilityOff(capabilities, "llm");
  /** 页头降级 chip：按合同能力顺序列出所有明确关闭项。 */
  const offCapabilities = CAPABILITY_KEYS.filter((key) => isCapabilityOff(capabilities, key));

  /** 关闭：ESC。 */
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  /** 卸载暂停音频；切换展开行 / tab / 查询 / 翻页时停止当前回听。 */
  useEffect(() => {
    return () => {
      playerRef.current?.dispose();
    };
  }, []);
  useEffect(() => {
    playerRef.current?.stop();
  }, [expandedClueId, tab, page, applied]);

  /** 展开详情“回听音频”：点同一行停止，点另一行自动停上一条；失败给出可读提示。 */
  const toggleClueAudio = (clueId: string): void => {
    void playerRef.current?.toggle(clueId, audioUrl(clueId));
  };

  /** 当前 tab 数据拉取（切换 tab / 查询 / 翻页触发）。 */
  useEffect(() => {
    let disposed = false;
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    const path = buildHistoryPath(tab, applied, { page, pageSize: HISTORY_PAGE_SIZE });
    void (async () => {
      try {
        const raw = await apiGet<unknown>(path, { signal: controller.signal });
        if (disposed) return;
        // 顶部汇总以接口 summary 为准；旧后端缺 summary 时保留上一次，避免切 tab 归零。
        if (tab === "clues") {
          const data = parseHistoryClues(raw);
          setClues(data);
          if (data.summary.total > 0 || data.total === 0) setSummary(data.summary);
        } else if (tab === "messages") {
          const data = parseHistoryMessages(raw);
          setMessages(data);
          if (data.summary.total > 0 || data.total === 0) setSummary(data.summary);
        } else {
          const data = parseHistoryRules(raw);
          setRules(data);
          if (data.summary.total > 0 || data.rules.length === 0) setSummary(data.summary);
          if (data.rules.length > 0) {
            setSelectedRuleKey((previous) =>
              previous && data.rules.some((rule) => rule.key === previous)
                ? previous
                : data.rules[0]?.key ?? null,
            );
          }
        }
      } catch (err) {
        if (disposed || isAbort(err)) return;
        setError(describeApiError(err));
      } finally {
        if (!disposed) setLoading(false);
      }
    })();
    return () => {
      disposed = true;
      controller.abort();
    };
  }, [tab, applied, page]);

  /** 从规则样例跳线索详情：线索页加载后自动展开对应行。 */
  useEffect(() => {
    if (tab !== "clues" || !focusClueId || !clues) return;
    if (clues.items.some((item) => item.clueId === focusClueId)) {
      setExpandedClueId(focusClueId);
    }
  }, [tab, clues, focusClueId]);

  const areaOptions = tree;
  const cellOptions = useMemo(() => {
    const area = tree.find((item) => item.area_id === draft.areaId);
    return area ? area.cells : [];
  }, [tree, draft.areaId]);

  const applyFilters = (): void => {
    if (draft.fromMs > draft.toMs) {
      setFormError("开始日期不能晚于结束日期");
      return;
    }
    setFormError(null);
    setExportMessage(null);
    setPage(1);
    setExpandedClueId(null);
    setFocusClueId(null);
    setApplied({ ...draft, inmateName: draft.inmateName.trim() });
  };

  const resetFilters = (): void => {
    const next = defaultHistoryFilters();
    setFormError(null);
    setExportMessage(null);
    setDraft(next);
    setApplied(next);
    setPage(1);
    setExpandedClueId(null);
    setFocusClueId(null);
  };

  const onExport = async (): Promise<void> => {
    if (exporting) return;
    // 导出行数：线索/消息按记录数；规则 tab 导出规则清单（行数=规则数，不是命中次数）。
    const currentTotal =
      tab === "clues" ? clues?.total ?? 0 : tab === "messages" ? messages?.total ?? 0 : rules?.rules.length ?? 0;
    if (currentTotal > HISTORY_EXPORT_LIMIT) {
      setExportMessage("当前筛选 " + currentTotal + " 条，超过导出上限 " + HISTORY_EXPORT_LIMIT + " 行，请缩小范围");
      return;
    }
    setExporting(true);
    setExportMessage(null);
    try {
      const filename = await exportHistoryCsv(tab, applied);
      setExportMessage("已导出 " + filename + "（上限 " + HISTORY_EXPORT_LIMIT + " 行）");
    } catch (err) {
      setExportMessage(err instanceof Error ? err.message : "导出失败，请缩小筛选范围后重试");
    } finally {
      setExporting(false);
    }
  };

  const total =
    tab === "clues" ? clues?.total ?? 0 : tab === "messages" ? messages?.total ?? 0 : rules?.totalHits ?? 0;
  const pageCount = tab === "rules" ? 1 : Math.max(1, Math.ceil(total / HISTORY_PAGE_SIZE));

  const clueItems = clues?.items ?? [];
  const messageItems = messages?.items ?? [];
  const ruleItems = rules?.rules ?? [];
  const selectedRule = ruleItems.find((rule) => rule.key === selectedRuleKey) ?? ruleItems[0] ?? null;
  const samples = useMemo(() => {
    const all = rules?.samples ?? [];
    if (!selectedRule) return all.slice(0, 5);
    const matched = all.filter((sample) => sample.rule === selectedRule.key || sample.rule === selectedRule.label);
    return (matched.length > 0 ? matched : all).slice(0, 5);
  }, [rules, selectedRule]);
  const trend = rules?.trend ?? [];
  const trendMax = Math.max(1, ...trend.map((point) => point.count));

  const openClueFromSample = (sample: HistorySampleRow): void => {
    setTab("clues");
    setPage(1);
    setFocusClueId(sample.clueId);
  };

  const currentItemsEmpty =
    !loading &&
    !error &&
    (tab === "clues" ? clueItems.length === 0 : tab === "messages" ? messageItems.length === 0 : ruleItems.length === 0);

  /** 线索行：等级/风险方向/来源版本徽标。 */
  const renderClueRow = (row: HistoryClueRow) => {
    const risk = riskMetaOf({ risk_dir: row.riskDir || null, risk_label: row.riskLabel || null });
    // 多风险（判级收口 §1.1）：主方向第一位 + 次方向弱化；旧数据无 riskDirs 时回落单方向渲染。
    const riskViews = riskDirViewsFromArrays(
      row.riskDir || null,
      row.riskLabel || null,
      row.riskDirs,
      row.riskLabels,
    );
    const multiRisk = riskViews.length > 1;
    const expanded = expandedClueId === row.clueId;
    const percent = (value: number | null): string =>
      value === null ? "—" : (readConfidencePercent(value) ?? 0) + "%";
    const latency = (value: number | null): string =>
      value === null ? "—" : Math.round(value) + "ms";
    return (
      <Fragment key={row.clueId}>
        <tr
          className={"v2-hist-row" + (expanded ? " is-open" : "")}
          data-clue-id={row.clueId}
          data-ai-unavailable={row.aiUnavailable ? "1" : undefined}
          onClick={() => setExpandedClueId(expanded ? null : row.clueId)}
        >
          <td className="v2-hist-nowrap">{formatHistoryTime(row.ts)}</td>
          <td>{[row.areaName, row.cellName].filter(Boolean).join(" · ") || "—"}</td>
          <td>{row.inmateName || "—"}</td>
          <td>
            <span className="v2-badge" data-tone={row.level === 1 ? "l1" : row.level === 2 ? "l2" : "l3"}>
              {row.level ? "L" + row.level : "—"}
            </span>
          </td>
          <td>
            {multiRisk ? (
              <span className="v2-hist-risk-dirs" data-risk-count={riskViews.length}>
                {riskViews.map((view, index) => (
                  <Fragment key={view.dir + "-" + String(index)}>
                    {index > 0 ? <span className="v2-risk-sep">/</span> : null}
                    <span
                      className={"v2-hist-risk" + (view.primary ? "" : " is-secondary")}
                      data-risk={view.dir}
                      data-role={view.primary ? "primary" : "secondary"}
                      style={{ color: view.primary ? view.color : view.color + "b3" }}
                      title={view.label + (view.primary ? "（主方向）" : "（次方向）")}
                    >
                      {view.label}
                    </span>
                  </Fragment>
                ))}
              </span>
            ) : (
              <span className="v2-hist-risk" style={{ color: risk.color }} title={risk.label}>
                {historyRiskLabel(row.riskDir, row.riskLabel)}
              </span>
            )}
          </td>
          <td className="v2-hist-cell-text" title={row.summary}>
            {row.summary || "—"}
          </td>
          <td>
            <span
              className={
                "v2-hist-version" +
                (row.version === "v2" ? " is-v2" : "") +
                (row.version === HISTORY_RULES_ONLY_LABEL ? " is-rules-only" : "")
              }
            >
              {row.version}
            </span>
          </td>
          <td>
            {historyStatusLabel(row.status)}
            {row.aiUnavailable ? (
              <span
                className="v2-degrade-badge v2-hist-ai-off"
                data-kind="ai-unavailable"
                title="AI 不可用：模型未返回或已隐藏（不伪造）"
              >
                AI 不可用
              </span>
            ) : null}
          </td>
        </tr>
        {expanded ? (
          <tr className="v2-hist-expand-row">
            <td colSpan={8}>
              <div className="v2-hist-detail">
                <div className="v2-hist-detail-block">
                  <h4>证据引用</h4>
                  {row.evidence.length > 0 ? (
                    row.evidence.map((quote, index) => (
                      <p key={index} className="v2-hist-quote">
                        「{quote}」
                      </p>
                    ))
                  ) : (
                    <p className="v2-note">未提供证据引用</p>
                  )}
                </div>
                <div className="v2-hist-detail-block">
                  <h4>理由</h4>
                  {row.reasonStandard ? (
                    <>
                      <div className="v2-hist-k">标准理由</div>
                      <p className="v2-hist-reason">{row.reasonStandard}</p>
                    </>
                  ) : null}
                  {row.reasonModel && row.reasonModel !== row.reasonStandard ? (
                    <>
                      <div className="v2-hist-k">模型补充</div>
                      <p className="v2-hist-reason v2-hist-reason--model">{row.reasonModel}</p>
                    </>
                  ) : null}
                  {!row.reasonStandard && !row.reasonModel ? (
                    <p className="v2-hist-reason">{row.reason || "旧线索未提供判级理由。"}</p>
                  ) : null}
                </div>
                <div className="v2-hist-detail-block">
                  <h4>AI 判级</h4>
                  {row.aiUnavailable ? (
                    <p className="v2-warn" data-kind="ai-unavailable">
                      AI 不可用：模型未返回（不伪造）
                    </p>
                  ) : row.ai ? (
                    <div className="v2-hist-ai">
                      <div className="v2-hist-ai-line">
                        <span>7B 主判</span>
                        <b>
                          {semanticLabelZh(row.ai.semanticLabel) || row.ai.semanticReason || "未提供"}
                        </b>
                        <em>
                          置信 {percent(row.ai.semanticConfidence)} · 耗时{" "}
                          {latency(row.ai.semanticLatencyMs)}
                        </em>
                      </div>
                      {row.ai.semanticReason ? (
                        <div className="v2-hist-ai-note">7B 理由：{row.ai.semanticReason}</div>
                      ) : null}
                      <div className="v2-hist-ai-line">
                        <span>4B 复核</span>
                        <b>{semanticLabelZh(row.ai.committeeLabel) || row.ai.committeeReason || "未提供"}</b>
                        <em>置信 {percent(row.ai.committeeConfidence)}</em>
                      </div>
                      <div className="v2-hist-ai-line">
                        <span>AI 复核</span>
                        <b>
                          {row.ai.reviewStatus === "ready"
                            ? "已复核"
                            : row.ai.reviewStatus === "pending"
                              ? "复核中"
                              : row.ai.reviewStatus === "failed"
                                ? "不可用（规则兜底）"
                                : "无记录"}
                        </b>
                        <em>
                          置信 {percent(row.ai.reviewConfidence)} · 耗时{" "}
                          {latency(row.ai.reviewLatencyMs)}
                        </em>
                      </div>
                      <div className="v2-hist-ai-line">
                        <span>置信/证据</span>
                        <b>
                          置信 {percent(row.ai.confidence)}
                          {row.ai.confidenceStrength
                            ? " · 证据强度 " +
                              (EVIDENCE_STRENGTH_LABELS[row.ai.confidenceStrength] ??
                                row.ai.confidenceStrength)
                            : ""}
                        </b>
                      </div>
                      {row.ai.reviewError ? (
                        <div className="v2-hist-ai-note v2-hist-ai-note--bad">
                          {row.ai.reviewError}
                        </div>
                      ) : null}
                    </div>
                  ) : (
                    <p className="v2-note">
                      {llmOff
                        ? "LLM 离线：规则判级（无 LLM），未调用 AI"
                        : "旧线索 / AI 未调用：无 AI 判级数据（不伪造）。"}
                    </p>
                  )}
                </div>
                <div className="v2-hist-detail-block">
                  <h4>AI 批注（解释，不参与判级）</h4>
                  {row.annotation === null ? (
                    <p className="v2-note">
                      {llmOff ? "LLM 离线：无对话批注" : "无对话批注（旧线索或单句窗口）。"}
                    </p>
                  ) : row.annotation.status === "pending" ? (
                    <p className="v2-note">AI 批注中…（窗口结束后自动生成）</p>
                  ) : row.annotation.status === "failed" || !row.annotation.valid ? (
                    <p className="v2-note" data-kind={row.aiUnavailable ? "ai-unavailable" : undefined}>
                      {row.aiUnavailable
                        ? "AI 不可用：批注未生成（不显示伪造内容）。"
                        : "批注不可用" +
                          (row.annotation.error ? "：" + row.annotation.error : "（模型/校验失败）") +
                          "。"}
                    </p>
                  ) : (
                    <div className="v2-hist-anno" data-role={row.annotation.role || "legacy"}>
                      {row.annotation.windowStart !== null ? (
                        <div className="v2-hist-anno-meta">
                          {formatHistoryTime(row.annotation.windowStart)}
                          {" – "}
                          {formatHistoryTime(row.annotation.windowEnd)}
                          {" · "}
                          {row.annotation.lines.length} 句
                        </div>
                      ) : null}
                      {row.annotation.lines.map((line) => (
                        <div key={line.idx + "-" + line.text} className="v2-hist-anno-line">
                          <span className="v2-hist-anno-idx">{line.idx}</span>
                          <span className="v2-hist-anno-text">{line.text}</span>
                          {line.annotation ? (
                            <span className="v2-hist-anno-note">{line.annotation}</span>
                          ) : null}
                        </div>
                      ))}
                      {row.annotation.levelHint ? (
                        <div className="v2-hist-anno-row">建议：{row.annotation.levelHint}</div>
                      ) : null}
                      {row.annotation.summaryReason ? (
                        <div className="v2-hist-anno-row">总结：{row.annotation.summaryReason}</div>
                      ) : null}
                      {row.annotation.plan ? (
                        <div className="v2-hist-anno-row">计划：{row.annotation.plan}</div>
                      ) : null}
                      {row.annotation.measures.length > 0 ? (
                        <div className="v2-hist-anno-row">
                          措施：{row.annotation.measures.join(" / ")}
                        </div>
                      ) : null}
                      <div className="v2-hist-anno-foot">
                        解释，不参与判级
                        {row.annotation.modelName ? " · " + row.annotation.modelName : ""}
                        {row.annotation.latencyMs !== null
                          ? " · " + Math.round(row.annotation.latencyMs) + "ms"
                          : ""}
                      </div>
                    </div>
                  )}
                </div>
                <div className="v2-hist-detail-block">
                  <h4>处置建议</h4>
                  <p className="v2-hist-measure">{row.measure || "—"}</p>
                </div>
                {/* 8502 合同 §3：仅 audio_available 的线索显示“回听音频”（/api/clues/{id}/audio）。 */}
                {row.audioAvailable ? (
                  <div className="v2-hist-detail-block v2-hist-audio-block">
                    <h4>音频</h4>
                    <div className="v2-hist-audio-row">
                      <button
                        type="button"
                        className={
                          "v2-btn v2-hist-audio" + (playingClueId === row.clueId ? " is-playing" : "")
                        }
                        data-testid="hist-audio"
                        data-clue-id={row.clueId}
                        data-audio-url={audioUrl(row.clueId)}
                        aria-pressed={playingClueId === row.clueId}
                        title={
                          playingClueId === row.clueId
                            ? "停止回听当前线索音频"
                            : "回听当前线索音频（/api/clues/" + row.clueId + "/audio）"
                        }
                        onClick={(event) => {
                          event.stopPropagation();
                          toggleClueAudio(row.clueId);
                        }}
                      >
                        {playingClueId === row.clueId ? "停止回听" : "回听音频"}
                      </button>
                      {audioError?.key === row.clueId ? (
                        <span className="v2-hist-audio-err" role="alert" data-audio-error="1">
                          播放失败：{audioError.text}
                        </span>
                      ) : null}
                    </div>
                  </div>
                ) : null}
              </div>
            </td>
          </tr>
        ) : null}
      </Fragment>
    );
  };

  return (
    <div className="v2-history" role="dialog" aria-label="历史记录">
      {/* 8502 历史回听：单 Audio 实例挂载点（隐藏，不占布局；首次点“回听音频”才 new Audio）。 */}
      <div ref={audioHostRef} hidden className="v2-audio-host" aria-hidden="true" />
      <header className="v2-hist-head">
        <button type="button" className="v2-hist-back" onClick={onClose}>
          ← 返回大屏
        </button>
        <h2>历史记录</h2>
        <span className="v2-hist-sub">值班复盘 · 线索 / 消息 / 规则命中</span>
        {offCapabilities.length > 0 ? (
          <span className="v2-hist-degrade" aria-label="降级能力">
            {offCapabilities.map((key) => (
              <span key={key} className="v2-hist-degrade-chip">
                {CAPABILITY_HINTS[key]}
              </span>
            ))}
          </span>
        ) : null}
        <div className="v2-hist-actions">
          {exportMessage ? <span className="v2-hist-export-msg">{exportMessage}</span> : null}
          <button
            type="button"
            className="v2-btn is-primary"
            disabled={exporting}
            onClick={() => {
              void onExport();
            }}
          >
            {exporting ? "导出中…" : "导出 CSV"}
          </button>
        </div>
      </header>

      <div className="v2-hist-filterbar">
        <label className="v2-hist-field" data-field="from">
          <span>开始日期</span>
          <input
            type="date"
            value={dateInputValue(draft.fromMs)}
            onChange={(event) => {
              const next = parseDateInput(event.target.value, false);
              if (next !== null) setDraft((previous) => ({ ...previous, fromMs: next }));
            }}
          />
        </label>
        <label className="v2-hist-field" data-field="to">
          <span>结束日期</span>
          <input
            type="date"
            value={dateInputValue(draft.toMs)}
            onChange={(event) => {
              const next = parseDateInput(event.target.value, true);
              if (next !== null) setDraft((previous) => ({ ...previous, toMs: next }));
            }}
          />
        </label>
        <label className="v2-hist-field" data-field="area">
          <span>监区</span>
          <select
            value={draft.areaId ?? ""}
            onChange={(event) =>
              setDraft((previous) => ({
                ...previous,
                areaId: event.target.value || null,
                cellId: null,
              }))
            }
          >
            <option value="">全部监区</option>
            {areaOptions.map((area) => (
              <option key={area.area_id} value={area.area_id}>
                {area.name}
              </option>
            ))}
          </select>
        </label>
        <label className="v2-hist-field" data-field="cell">
          <span>监室</span>
          <select
            value={draft.cellId ?? ""}
            disabled={!draft.areaId}
            onChange={(event) =>
              setDraft((previous) => ({ ...previous, cellId: event.target.value || null }))
            }
          >
            <option value="">{draft.areaId ? "全部监室" : "先选监区"}</option>
            {cellOptions.map((cell) => (
              <option key={cell.cell_id} value={cell.cell_id}>
                {cell.name}
              </option>
            ))}
          </select>
        </label>
        <label className="v2-hist-field v2-hist-field--name" data-field="name">
          <span>犯人姓名</span>
          <input
            type="text"
            value={draft.inmateName}
            placeholder="模糊匹配"
            onChange={(event) =>
              setDraft((previous) => ({ ...previous, inmateName: event.target.value }))
            }
            onKeyDown={(event) => {
              if (event.key === "Enter") applyFilters();
            }}
          />
        </label>
        <div className="v2-hist-field" data-field="levels">
          <span>等级</span>
          <div className="v2-hist-chips" role="group" aria-label="等级筛选（可多选）">
            <button
              type="button"
              className={"v2-fchip" + (draft.levels.length === 0 ? " is-on" : "")}
              onClick={() => setDraft((previous) => ({ ...previous, levels: [] }))}
            >
              全部
            </button>
            {LEVELS.map((level) => (
              <button
                key={level}
                type="button"
                className={"v2-fchip" + (draft.levels.includes(level) ? " is-on" : "")}
                onClick={() =>
                  setDraft((previous) => ({
                    ...previous,
                    levels: previous.levels.includes(level)
                      ? previous.levels.filter((item) => item !== level)
                      : [...previous.levels, level].sort((a, b) => a - b),
                  }))
                }
              >
                L{level}
              </button>
            ))}
          </div>
        </div>
        <label className="v2-hist-field" data-field="risk">
          <span>风险方向</span>
          <select
            value={draft.riskDir ?? ""}
            onChange={(event) =>
              setDraft((previous) => ({
                ...previous,
                riskDir: (event.target.value || null) as HistoryFilters["riskDir"],
              }))
            }
          >
            {RISK_OPTIONS.map((option) => (
              <option key={option.value ?? "all"} value={option.value ?? ""}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <label className="v2-hist-field" data-field="status">
          <span>复核状态</span>
          <select
            value={draft.status}
            onChange={(event) =>
              setDraft((previous) => ({
                ...previous,
                status: event.target.value as HistoryFilters["status"],
              }))
            }
          >
            {HISTORY_STATUS_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <div className="v2-hist-filter-actions">
          <button type="button" className="v2-btn is-primary" onClick={applyFilters}>
            查询
          </button>
          <button type="button" className="v2-btn" onClick={resetFilters}>
            重置
          </button>
        </div>
        {formError ? <div className="v2-hist-form-error">{formError}</div> : null}
      </div>

      <div className="v2-hist-summary" aria-label="当前筛选汇总">
        <div className="v2-hist-sum-card v2-hist-sum-card--total">
          <span>总线索</span>
          <b>{summary.total}</b>
        </div>
        <div className="v2-hist-sum-card v2-hist-sum-card--l1">
          <span>L1</span>
          <b>{summary.l1}</b>
        </div>
        <div className="v2-hist-sum-card v2-hist-sum-card--l2">
          <span>L2</span>
          <b>{summary.l2}</b>
        </div>
        <div className="v2-hist-sum-card v2-hist-sum-card--l3">
          <span>L3</span>
          <b>{summary.l3}</b>
        </div>
        <div className="v2-hist-sum-card v2-hist-sum-card--rule">
          <span>规则命中</span>
          <b>{summary.ruleHits}</b>
        </div>
      </div>

      <nav className="v2-hist-tabs" aria-label="历史记录分类">
        {HISTORY_TABS.map((item) => (
          <button
            key={item.key}
            type="button"
            className={"v2-hist-tab" + (tab === item.key ? " is-on" : "")}
            aria-pressed={tab === item.key}
            onClick={() => {
              setTab(item.key);
              setPage(1);
              setExpandedClueId(null);
            }}
          >
            {item.label}
          </button>
        ))}
        <span className="v2-hist-tab-meta">
          {tab === "rules" ? "规则命中总数 " + (rules?.totalHits ?? 0) : "共 " + total + " 条"}
        </span>
      </nav>

      <div className="v2-hist-content">
        {error ? <div className="v2-hist-error">历史接口异常：{error}（接口就绪后自动恢复）</div> : null}
        {currentItemsEmpty ? <div className="v2-hist-empty">当前筛选下没有记录</div> : null}

        {tab === "clues" ? (
          <>
            {focusClueId && !loading && clueItems.length > 0 && !clueItems.some((item) => item.clueId === focusClueId) ? (
              <div className="v2-hist-hint">样例线索不在当前筛选结果中，可调整筛选后查看。</div>
            ) : null}
            <div className="v2-hist-table-wrap">
              <table className="v2-hist-table v2-hist-table--clues">
                <thead>
                  <tr>
                    <th>时间</th>
                    <th>监区/监室</th>
                    <th>犯人</th>
                    <th>等级</th>
                    <th>风险方向</th>
                    <th>摘要</th>
                    <th>来源版本</th>
                    <th>复核状态</th>
                  </tr>
                </thead>
                <tbody>{clueItems.map(renderClueRow)}</tbody>
              </table>
            </div>
          </>
        ) : null}

        {tab === "messages" ? (
          <div className="v2-hist-table-wrap">
            <table className="v2-hist-table v2-hist-table--messages">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>监室</th>
                  <th>犯人</th>
                  <th>原文</th>
                  <th>情绪标签</th>
                  {acousticOff ? null : <th>声学标签</th>}
                  <th>关联线索</th>
                </tr>
              </thead>
              <tbody>
                {messageItems.map((row) => (
                  <tr key={row.messageId} className="v2-hist-row">
                    <td className="v2-hist-nowrap">{formatHistoryTime(row.ts)}</td>
                    <td>{row.cellName || "—"}</td>
                    <td>{row.inmateName || "—"}</td>
                    <td className="v2-hist-cell-text" title={row.text}>
                      {row.text || "—"}
                    </td>
                    <td>
                      <FineEmotionTag
                        label={
                          predictFineEmotion({
                            text: row.text,
                            emotion: row.emotion,
                            emotionScore: row.emotionScore,
                          }).label
                        }
                        size="xs"
                      />
                    </td>
                    {acousticOff ? null : (
                      <td>{row.acoustic.length > 0 ? row.acoustic.join(" / ") : "—"}</td>
                    )}
                    <td>
                      {row.clueId ? (
                        <button
                          type="button"
                          className="v2-mini-btn"
                          onClick={() => {
                            setTab("clues");
                            setPage(1);
                            setFocusClueId(row.clueId);
                          }}
                        >
                          查看线索
                        </button>
                      ) : (
                        "—"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}

        {tab === "rules" ? (
          <div className="v2-hist-rules">
            <div className="v2-hist-rules-main">
              <div className="v2-hist-trend">
                <div className="v2-hist-block-head">
                  <h3>近 30 天每日命中</h3>
                  <span className="v2-mut">规则命中 {rules?.totalHits ?? 0} 次</span>
                </div>
                <div className="v2-hist-trend-bars" aria-hidden="true">
                  {trend.length > 0 ? (
                    trend.map((point) => (
                      <span
                        key={point.label}
                        className="v2-hist-trend-bar"
                        style={{ height: Math.max(6, Math.round((point.count / trendMax) * 100)) + "%" }}
                        title={point.label + " · " + point.count + " 次"}
                      />
                    ))
                  ) : (
                    <span className="v2-note">暂无趋势数据</span>
                  )}
                </div>
              </div>
              <div className="v2-hist-table-wrap">
                <table className="v2-hist-table v2-hist-table--rules">
                  <thead>
                    <tr>
                      <th>规则</th>
                      <th>命中</th>
                      <th>占比</th>
                      <th>最近命中</th>
                    </tr>
                  </thead>
                  <tbody>
                    {ruleItems.map((rule) => (
                      <tr
                        key={rule.key}
                        className={
                          "v2-hist-row" + (selectedRule?.key === rule.key ? " is-open" : "")
                        }
                        onClick={() => setSelectedRuleKey(rule.key)}
                      >
                        <td>{rule.label}</td>
                        <td>{rule.count}</td>
                        <td>{Math.round(rule.ratio * 100)}%</td>
                        <td className="v2-hist-nowrap">{formatHistoryTime(rule.lastTs)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
            <div className="v2-hist-samples">
              <div className="v2-hist-block-head">
                <h3>最近样例</h3>
                <span className="v2-mut">
                  {selectedRule ? selectedRule.label : "全部规则"} · {samples.length} 条
                </span>
              </div>
              {samples.length > 0 ? (
                samples.map((sample) => (
                  <button
                    key={sample.clueId}
                    type="button"
                    className="v2-hist-sample"
                    onClick={() => openClueFromSample(sample)}
                    title="查看线索详情"
                  >
                    <span className="v2-hist-sample-meta">
                      {formatHistoryTime(sample.ts)} · {[sample.cellName, sample.inmateName].filter(Boolean).join(" · ") || "—"}
                      {sample.level ? " · L" + sample.level : ""}
                    </span>
                    <span className="v2-hist-sample-text">{sample.text || "—"}</span>
                  </button>
                ))
              ) : (
                <div className="v2-note">当前筛选下没有样例</div>
              )}
            </div>
          </div>
        ) : null}

        {tab !== "rules" ? (
          <div className="v2-hist-pager">
            <span className="v2-mut">共 {total} 条</span>
            <button
              type="button"
              className="v2-btn"
              disabled={page <= 1 || loading}
              onClick={() => setPage((value) => Math.max(1, value - 1))}
            >
              上一页
            </button>
            <span className="v2-hist-page">
              第 {page} / {pageCount} 页
            </span>
            <button
              type="button"
              className="v2-btn"
              disabled={page >= pageCount || loading}
              onClick={() => setPage((value) => Math.min(pageCount, value + 1))}
            >
              下一页
            </button>
          </div>
        ) : null}

        {loading ? <div className="v2-hist-loading">加载中…</div> : null}
      </div>
    </div>
  );
}
