import { formatTs, type ExplainV1, type Level } from "@wscf/shared";
import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { audioUrl, describeAudioPlaybackError } from "../lib/audio";
import { riskDirViewsOf, riskMetaOf, riskTitleOf, type ClueItem } from "../lib/clues";
import {
  aiUnavailableOf,
  evidenceStrengthOf,
  isMergedClue,
  levelOf,
  mergedContextRows,
  mergedLevelText,
  mergedMessageCount,
  parseAiReview,
  parseDialogAnnotation,
  readConfidencePercent,
  reasonModelOf,
  reasonStandardOf,
  semanticLabelZh,
  toneOf,
} from "../lib/explain";
import {
  relatedRoleLabel,
  resolveMessageAudioUrl,
  type RelatedPayload,
} from "../lib/related";
import {
  SCENE_KIND_LABELS,
  SCENE_STATE_LABELS,
  sceneConfidencePercent,
  sceneOfExplain,
  sceneTooltip,
} from "../lib/scene";

interface Props {
  clue: ClueItem;
  explain: ExplainV1 | null;
  related: RelatedPayload | null;
  loading: boolean;
  error: string | null;
  now: number;
  reviewPending: boolean;
  onClose: () => void;
  onRefresh: () => void;
  onReview: (clueId: string, status?: "reviewed" | "closed") => Promise<void>;
}

function gradeText(level: Level | null, explain: ExplainV1 | null): string {
  return explain?.grade ?? (level ? "L" + level : "—");
}

function confidenceText(value: number | null | undefined): string {
  const percent = readConfidencePercent(value);
  return percent === null ? "—" : percent + "%";
}

function latencyText(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? Math.round(value) + "ms" : "—";
}

/** 抽屉分区标题（2026-12-15 修复：恢复五段业务/AI 展示，规则细节仍在历史记录）。 */
function SectionTitle({ no, children }: { no: string; children: ReactNode }) {
  return (
    <div className="v2-dt">
      <span className="v2-dt-no" aria-hidden="true">
        {no}
      </span>
      <span className="v2-dt-text">{children}</span>
    </div>
  );
}

/** 原文命中短语高亮（与卡片同口径）。 */
function highlight(text: string, phrase: string | null | undefined): ReactNode {
  const source = String(text || "");
  const target = String(phrase || "");
  if (!source) return "—";
  if (!target || !source.includes(target)) return source;
  const parts: ReactNode[] = [];
  let cursor = 0;
  let index = source.indexOf(target, cursor);
  let key = 0;
  while (index >= 0) {
    if (index > cursor) parts.push(source.slice(cursor, index));
    parts.push(<mark key={"m" + key}>{target}</mark>);
    key += 1;
    cursor = index + target.length;
    index = source.indexOf(target, cursor);
  }
  if (cursor < source.length) parts.push(source.slice(cursor));
  return parts;
}

/**
 * 解释抽屉（判级显示修复 2026-12-15 §4 / 判级收口 2026-12-16 §1.1/§1.3/§1.4）：五段
 *   01 证据引用 / 02 理由（标准+模型）/ 03 AI 判级（主判复核 + 7B/4B + 置信/耗时）/
 *   04 AI 批注（解释，不参与判级）/ 05 处置建议。
 * AI 不可用（reason_model_hidden / semantic.available=false）时抽屉标「AI 不可用」，批注不伪造内容。
 * 分数构成、判级路径·拦截项、窗口覆盖等规则细节仍只留在「历史记录 → 规则命中」；
 * 旧线索缺 AI/批注字段时逐块降级展示，不崩、不伪造。
 */
export function ExplainDrawer({
  clue,
  explain,
  related,
  loading,
  error,
  now,
  reviewPending,
  onClose,
  onRefresh,
  onReview,
}: Props) {
  const [playingKey, setPlayingKey] = useState<string | null>(null);
  const [audioError, setAudioError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [mergedExpanded, setMergedExpanded] = useState(false);
  const audioRef = useRef<HTMLAudioElement | null>(null);

  const level = levelOf(clue, explain);
  const tone = toneOf(level);
  const grade = gradeText(level, explain);
  const rawText = explain?.raw_text || clue.context_refs[0]?.text || clue.chair_summary || "";
  const matched = explain?.fast_path?.matched_phrase ?? null;
  const semantic = explain?.semantic ?? null;
  const committee = explain?.committee ?? null;
  const measures = explain?.measures ?? null;
  const risk = riskMetaOf(clue);
  const riskTitle = riskTitleOf(clue, risk);
  /** 多风险（§1.1）：主方向高亮 + 次方向弱化；单方向/旧线索保持单文本，不改旧 DOM。 */
  const riskViews = riskDirViewsOf(clue, explain);
  const evidence = evidenceStrengthOf(explain);
  const scene = sceneOfExplain(explain);
  const sceneConfidence = sceneConfidencePercent(scene);

  /** 修复 B：标准理由为主、模型理由为次；旧线索无标准理由按原理由降级展示。 */
  const standardReason = reasonStandardOf(explain);
  const modelReason = reasonModelOf(explain) || semantic?.reason || committee?.reason || "";
  const primaryReason = standardReason || modelReason || clue.chair_summary || "";
  const secondaryModelReason =
    standardReason && modelReason && modelReason !== standardReason ? modelReason : "";

  /** AI 主判/异步复核（R3/R4 字段；旧线索无则降级）。 */
  const aiReview = parseAiReview(explain);
  const aiReviewStateText =
    aiReview?.status === "ready"
      ? "已复核"
      : aiReview?.status === "pending"
        ? "复核中…"
        : aiReview?.status === "failed"
          ? "不可用（规则兜底）"
          : "无异步复核记录";
  const reviewForModel = aiReview && aiReview.status === "ready" ? aiReview : null;

  /** 对话批注（R1–R9）：pending / ready / failed 三态。 */
  const dialogAnnotation = parseDialogAnnotation(explain);
  const dialogLines = dialogAnnotation?.lines ?? [];
  const dialogSummary = dialogAnnotation?.summary ?? null;

  /**
   * 合并卡（§1.2）：只认 explain 的 corrections.merged / context.merged_from；
   * 后端关闭合并后这些字段自然不再产生，前端不按窗口/句数本地合成；旧合并数据照常展示。
   * related.merged_messages 优先，列表接口 clue.merged_messages 兜底。
   */
  const merged = isMergedClue(explain);
  const mergedMessages = related?.merged_messages?.length
    ? related.merged_messages
    : clue.merged_messages;
  const mergedCount = mergedMessageCount(clue, explain);
  const mergedLevels = merged ? mergedLevelText(explain) : "";
  const mergedFallback = merged && mergedMessages.length === 0;
  const fallbackMergedRows = mergedFallback ? mergedContextRows(clue, 3) : [];
  const fallbackMergedRowsAll = mergedFallback ? mergedContextRows(clue, 50) : [];
  const displayMergedCount = mergedFallback
    ? Math.max(mergedCount, fallbackMergedRowsAll.length)
    : mergedCount;
  const canExpandMerged = mergedFallback
    ? fallbackMergedRowsAll.length > 3
    : mergedMessages.length > 3;
  const expandMergedLabel = mergedFallback
    ? "展开全部 " + fallbackMergedRowsAll.length + " 条上下文"
    : "展开全部 " + mergedMessages.length + " 条";

  const signTimeout = Number(measures?.sign_timeout_sec || 60);
  const remaining = Math.max(0, Math.ceil(signTimeout - Math.max(0, (now - clue.ts) / 1000)));

  /** 处置建议：后端 measures 原样展示；旧线索退回占位（不写死案例）。 */
  const measureText = String(measures?.text || "").trim();
  const pushText = measures?.push === false ? "不推送" : measures?.push ? "推送值班民警" : "—";

  /** 关闭：ESC / 点抽屉外空白。 */
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") onClose();
    };
    const onDocumentClick = (event: MouseEvent): void => {
      const target = event.target as HTMLElement | null;
      if (!target) return;
      if (target.closest(".v2-drawer") || target.closest(".v2-card") || target.closest("button")) return;
      onClose();
    };
    document.addEventListener("keydown", onKeyDown);
    document.addEventListener("click", onDocumentClick);
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("click", onDocumentClick);
    };
  }, [onClose]);

  useEffect(() => {
    return () => {
      audioRef.current?.pause();
      audioRef.current = null;
    };
  }, []);

  const playAudio = async (key: string, url: string): Promise<void> => {
    setAudioError(null);
    if (playingKey === key) {
      audioRef.current?.pause();
      setPlayingKey(null);
      return;
    }
    const element = audioRef.current ?? new Audio();
    audioRef.current = element;
    element.pause();
    element.src = url;
    element.onended = () => setPlayingKey(null);
    element.onerror = () => {
      setPlayingKey(null);
      void describeAudioPlaybackError(clue.clue_id).then(setAudioError);
    };
    setPlayingKey(key);
    try {
      await element.play();
    } catch {
      setPlayingKey(null);
      setAudioError(await describeAudioPlaybackError(clue.clue_id));
    }
  };

  const runReview = async (): Promise<void> => {
    setActionError(null);
    try {
      await onReview(clue.clue_id, "reviewed");
    } catch (err) {
      setActionError(err instanceof Error ? err.message : "操作失败，请重试");
    }
  };

  const traceText = [explain?.trace_id, clue.clue_id, explain?.session_id].filter(Boolean).join(" / ");

  const copyTrace = (): void => {
    if (!traceText) return;
    const pending = navigator.clipboard?.writeText(traceText);
    if (pending) void pending.catch(() => undefined);
  };

  /** AI 不可用（§1.4）：reason_model_hidden=true 或 semantic.available=false。 */
  const aiUnavailable = aiUnavailableOf(explain);
  const hasAiData = !!(semantic || committee || aiReview);

  return (
    <section className="v2-drawer" role="dialog" aria-label="判级解释">
      <header className="v2-drawer-head">
        <h2>判级解释</h2>
        <span className="v2-badge" data-tone={tone}>
          {grade}
        </span>
        <span className="v2-drawer-meta">
          {riskViews.length >= 2 ? (
            <b className="v2-drawer-risk is-multi" title={riskTitle}>
              {riskViews.map((view, index) => (
                <Fragment key={view.dir}>
                  {index > 0 ? (
                    <span className="v2-risk-sep" aria-hidden="true">
                      /
                    </span>
                  ) : null}
                  <span
                    className={"v2-risk-dir" + (view.primary ? " is-primary" : " is-secondary")}
                    data-risk={view.known ? view.dir : "danger"}
                    data-risk-known={view.known ? "1" : "0"}
                    data-role={view.primary ? "primary" : "secondary"}
                    style={
                      view.primary
                        ? {
                            color: view.color,
                            borderColor: view.color + "59",
                            background: view.color + "12",
                          }
                        : {
                            color: view.color + "cc",
                            borderColor: view.color + "33",
                            background: "transparent",
                          }
                    }
                    title={
                      view.primary
                        ? riskTitleOf(
                            { risk_dir: view.dir, risk_label: view.label },
                            riskMetaOf({ risk_dir: view.dir, risk_label: view.label }),
                          )
                        : "次风险方向：" +
                          view.label +
                          "（解释用，不参与判级；主判仍为 " +
                          riskViews[0].label +
                          "）"
                    }
                  >
                    {view.label}
                  </span>
                </Fragment>
              ))}
            </b>
          ) : (
            <b className="v2-drawer-risk" style={{ color: risk.color }} title={riskTitle}>
              {risk.label}
            </b>
          )}
          {clue.room || clue.inmate_name
            ? " · " + [clue.room, clue.inmate_name].filter(Boolean).join(" · ")
            : ""}
          {" · " + formatTs(clue.ts) + " · " + clue.clue_id}
        </span>
        {aiUnavailable ? (
          <span
            className="v2-degrade-badge"
            data-kind="ai-unavailable"
            title="AI 不可用：模型未返回或理由被隐藏，批注不伪造"
          >
            AI 不可用
          </span>
        ) : null}
        <div className="v2-drawer-actions">
          <button type="button" className="v2-btn" onClick={onRefresh}>
            刷新
          </button>
          <button type="button" className="v2-btn" onClick={onClose}>
            收起
          </button>
        </div>
      </header>

      <div className="v2-drawer-body">
        {loading ? <div className="v2-drawer-state">解释数据加载中…</div> : null}
        {error ? <div className="v2-drawer-state is-error">解释接口异常：{error}</div> : null}

        {/* 01 证据引用 + 02 理由（标准 + 模型） */}
        <div className="v2-dcol">
          <SectionTitle no="01">证据引用</SectionTitle>
          <div className="v2-ev">
            <div className="v2-ev-q">「{highlight(rawText, matched)}」</div>
            {evidence || scene ? (
              <div className="v2-kv">
                {evidence ? (
                  <>
                    <span>证据强度</span>
                    <b className={"v2-evidence-text is-" + evidence.strength}>
                      证据：{evidence.label}
                    </b>
                  </>
                ) : null}
                {scene ? (
                  <>
                    <span>场景</span>
                    <b>{SCENE_STATE_LABELS[scene.state]}</b>
                  </>
                ) : null}
              </div>
            ) : null}
          </div>
          {semantic?.evidence_quotes && semantic.evidence_quotes.length > 0 ? (
            <div className="v2-quotes">
              {semantic.evidence_quotes.map((quote, index) => (
                <div key={index} className="v2-quote-line">
                  「{quote}」
                </div>
              ))}
            </div>
          ) : null}
          {related && related.messages.length > 0 ? (
            <div className="v2-msg-list">
              {related.messages.map((message) => {
                const key = "msg-" + message.message_id;
                return (
                  <div key={key} className="v2-msg-line">
                    <span className="v2-mut">{relatedRoleLabel(message.role)}</span>
                    <span className="v2-msg-line-text">{message.text}</span>
                    <button
                      type="button"
                      className="v2-mini-btn"
                      disabled={!message.audio_available}
                      onClick={() => {
                        void playAudio(key, resolveMessageAudioUrl(message, related, clue.clue_id));
                      }}
                    >
                      {!message.audio_available ? "无音频" : playingKey === key ? "停止" : "播放"}
                    </button>
                  </div>
                );
              })}
            </div>
          ) : null}
          {audioError ? <div className="v2-warn">音频不可用：{audioError}</div> : null}

          {merged ? (
            <div className="v2-merged-panel">
              <div className="v2-merged-head">
                <b>{mergedLevels}</b>
                <span>{displayMergedCount} 条 · 窗口合并证据</span>
              </div>
              <div className="v2-merged-list">
                {mergedFallback ? (
                  <>
                    {(mergedExpanded ? fallbackMergedRowsAll : fallbackMergedRows).map((row) => (
                      <div key={row.key} className="v2-merged-detail">
                        <span className="v2-merged-ts">
                          {row.ts !== null ? formatTs(row.ts, false) : "—"}
                        </span>
                        <span className="v2-merged-text" title={row.text}>
                          {row.text}
                        </span>
                        <span className="v2-merged-tag">{row.label}</span>
                      </div>
                    ))}
                  </>
                ) : (
                  (mergedExpanded ? mergedMessages : mergedMessages.slice(0, 3)).map(
                    (message, index) => (
                      <div
                        key={(message.message_id ?? "m") + "-" + index}
                        className="v2-merged-detail"
                      >
                        <span className="v2-merged-ts">{formatTs(message.ts, false)}</span>
                        <span className="v2-merged-text" title={message.text}>
                          {message.text}
                        </span>
                        <span className="v2-merged-tag">
                          {message.category_zh || message.category || (message.level ? "L" + message.level : "—")}
                        </span>
                      </div>
                    ),
                  )
                )}
              </div>
              {canExpandMerged ? (
                <button
                  type="button"
                  className="v2-merged-toggle"
                  onClick={() => setMergedExpanded((value) => !value)}
                >
                  {mergedExpanded ? "收起" : expandMergedLabel}
                </button>
              ) : null}
            </div>
          ) : null}

          <SectionTitle no="02">理由</SectionTitle>
          {scene ? (
            <div
              className="v2-scene-row"
              data-state={scene.state}
              title={sceneTooltip(scene) ?? undefined}
            >
              <span className="v2-scene-row-k">场景判断</span>
              <b className="v2-scene-row-v">
                {SCENE_STATE_LABELS[scene.state]}
                {scene.kind ? " · " + SCENE_KIND_LABELS[scene.kind] : ""}
              </b>
              {sceneConfidence !== null ? (
                <span className="v2-scene-row-c">置信 {sceneConfidence}%</span>
              ) : null}
              {scene.reason ? <span className="v2-scene-row-r">{scene.reason}</span> : null}
            </div>
          ) : null}
          <div className="v2-reason-block">
            {standardReason ? (
              <>
                <div className="v2-reason-k">标准理由</div>
                <p className="v2-reason-text">{primaryReason}</p>
              </>
            ) : null}
            {secondaryModelReason ? (
              <>
                <div className="v2-reason-k v2-reason-k--model">模型补充</div>
                <p className="v2-reason-text v2-reason-text--model">{secondaryModelReason}</p>
              </>
            ) : null}
            {!standardReason && primaryReason ? (
              <>
                <div className="v2-reason-k">判级理由（旧线索无标准理由）</div>
                <p className="v2-reason-text">{primaryReason}</p>
              </>
            ) : null}
            {!standardReason && !primaryReason ? (
              <div className="v2-note">旧线索未提供判级理由。</div>
            ) : null}
            {merged ? <div className="v2-note">{mergedLevels}</div> : null}
          </div>
        </div>

        {/* 03 AI 判级：AI 主判/复核 + 7B/4B + 置信度/耗时 */}
        <div className="v2-dcol">
          <SectionTitle no="03">AI 判级</SectionTitle>
          {/* §1.4：AI 不可用时「AI 不可用」优先于任何残留 AI 字段，避免展示空壳「未提供」数据。 */}
          {aiUnavailable ? (
            <div className="v2-warn" data-kind="ai-unavailable">
              AI 不可用：本次未返回模型判级（模型理由已隐藏，按规则标准理由展示）。
            </div>
          ) : hasAiData ? (
            <>
              <div className="v2-ai-review" data-state={aiReview?.status ?? "none"}>
                <div className="v2-kv">
                  <span>AI 主判/复核</span>
                  <b>{aiReviewStateText}</b>
                  {aiReview?.model || semantic?.model ? (
                    <>
                      <span>模型</span>
                      <b>{aiReview?.model || semantic?.model}</b>
                    </>
                  ) : null}
                  {aiReview?.status === "ready" ? (
                    <>
                      <span>结论</span>
                      <b>{semanticLabelZh(aiReview.semantic) || aiReview.risk_dir || "—"}</b>
                    </>
                  ) : null}
                  <span>置信</span>
                  <b>{confidenceText(aiReview?.confidence ?? semantic?.confidence)}</b>
                  <span>耗时</span>
                  <b>{latencyText(aiReview?.latency_ms ?? semantic?.latency_ms)}</b>
                </div>
                {aiReview?.reason ? <div className="v2-anno-row">理由：{aiReview.reason}</div> : null}
                {aiReview?.evidence_quote ? (
                  <div className="v2-anno-row">引用：「{aiReview.evidence_quote}」</div>
                ) : null}
                {aiReview?.error ? <div className="v2-note">错误：{aiReview.error}</div> : null}
              </div>

              <div className="v2-models">
                <div className="v2-model">
                  <div className="v2-model-h">
                    7B · {semantic?.model || reviewForModel?.model || "qwen2.5-7b"}
                  </div>
                  <div className="v2-model-v">
                    {semanticLabelZh(semantic?.label) ||
                      (reviewForModel
                        ? semanticLabelZh(reviewForModel.semantic) || reviewForModel.risk_dir || "已复核"
                        : "未提供")}
                  </div>
                  <div className="v2-model-x">
                    {semantic?.reason ||
                      (reviewForModel ? reviewForModel.reason || "异步复核完成" : "未提供理由")}
                  </div>
                  <div className="v2-model-meta">
                    置信 {confidenceText(semantic?.confidence ?? reviewForModel?.confidence)} · 耗时{" "}
                    {latencyText(semantic?.latency_ms ?? reviewForModel?.latency_ms)}
                  </div>
                </div>
                <div className="v2-model">
                  <div className="v2-model-h">4B · {committee?.model_4b || "qwen3-4b"}</div>
                  <div className="v2-model-v">
                    {semanticLabelZh(committee?.label) || committee?.label || "未提供"}
                  </div>
                  <div className="v2-model-x">{committee?.reason || "未提供理由"}</div>
                  <div className="v2-model-meta">
                    置信 {confidenceText(committee?.confidence)} · 耗时 {latencyText(committee?.latency_ms)}
                  </div>
                </div>
              </div>
              {committee?.disagreement ? (
                <div className="v2-warn">7B/4B 结论不一致，建议人工复核。</div>
              ) : null}
              {committee?.conservative_choice ? (
                <div className="v2-note">保守选择：{committee.conservative_choice}</div>
              ) : null}
            </>
          ) : (
            <div className="v2-note">旧线索 / AI 未调用：无 AI 判级数据（不伪造）。</div>
          )}
        </div>

        {/* 04 AI 批注（解释，不参与判级）+ 05 处置建议 */}
        <div className="v2-dcol v2-dcol--actions">
          <div className="v2-dcol-scroll">
          <SectionTitle no="04">AI 批注（解释，不参与判级）</SectionTitle>
          {dialogAnnotation === null ? (
            aiUnavailable ? (
              <div className="v2-note" data-kind="ai-unavailable">
                AI 不可用：批注未生成（不显示伪造内容）。
              </div>
            ) : (
              <div className="v2-note">无对话批注（旧线索或单句窗口）。</div>
            )
          ) : dialogAnnotation.status === "pending" ? (
            <div className="v2-note">AI 批注中…（窗口结束后自动生成，仅供参考）</div>
          ) : dialogAnnotation.status === "failed" || !dialogAnnotation.valid ? (
            aiUnavailable ? (
              <div className="v2-note" data-kind="ai-unavailable">
                AI 不可用：批注未生成（不显示伪造内容）。
              </div>
            ) : (
              <div className="v2-note">
                批注不可用{dialogAnnotation.error ? "：" + dialogAnnotation.error : "（模型/校验失败）"}。
              </div>
            )
          ) : (
            <div
              className="v2-anno"
              data-role={dialogAnnotation.role || "legacy"}
              data-explain-only="1"
            >
              <div className="v2-anno-meta">
                窗口 {formatTs(dialogAnnotation.window?.start_ts ?? null, false)}
                {" – "}
                {formatTs(dialogAnnotation.window?.end_ts ?? null, false)}
                {" · "}
                {dialogLines.length} 句
                {dialogAnnotation.window?.clue_id
                  ? " · 触发线索 " + dialogAnnotation.window.clue_id
                  : ""}
              </div>
              <div className="v2-anno-lines">
                {dialogLines.map((line) => (
                  <div key={line.idx} className="v2-anno-line" data-risk={line.risk}>
                    <span className="v2-anno-idx">{line.idx}</span>
                    <span className="v2-anno-text">{highlight(line.text, line.evidence)}</span>
                    {line.annotation ? <span className="v2-anno-note">{line.annotation}</span> : null}
                  </div>
                ))}
              </div>
              {dialogSummary ? (
                <div className="v2-anno-summary">
                  {dialogSummary.level_hint ? (
                    <div className="v2-anno-kv" title="批注建议不参与判级">
                      <span>参考建议（不判级）</span>
                      <b>{dialogSummary.level_hint}</b>
                    </div>
                  ) : null}
                  {dialogSummary.reason ? (
                    <div className="v2-anno-row">总结：{dialogSummary.reason}</div>
                  ) : null}
                  {dialogSummary.plan ? (
                    <div className="v2-anno-row">计划：{dialogSummary.plan}</div>
                  ) : null}
                  {dialogSummary.measures && dialogSummary.measures.length > 0 ? (
                    <div className="v2-anno-row">措施：{dialogSummary.measures.join(" / ")}</div>
                  ) : null}
                </div>
              ) : null}
              <div className="v2-anno-foot">
                AI 批注 · 解释，不参与判级
                {dialogAnnotation.model?.name ? " · " + dialogAnnotation.model.name : ""}
                {typeof dialogAnnotation.model?.latency_ms === "number"
                  ? " · " + dialogAnnotation.model.latency_ms + "ms"
                  : ""}
              </div>
            </div>
          )}

          <SectionTitle no="05">处置建议</SectionTitle>
          <div className="v2-measure-block">
            <p className="v2-measure-text">{measureText || "—"}</p>
            <div className="v2-kv v2-kv-col">
              <span>推送</span>
              <b>{pushText}</b>
              <span>优先级</span>
              <b>{measures?.priority || "—"}</b>
              <span>签收</span>
              <b>
                {measures?.sign_required === false
                  ? "无需签收"
                  : level === 1
                    ? "60s 倒计时 · 剩余 " + remaining + "s"
                    : "—"}
              </b>
              <span>复核状态</span>
              <b>{explain?.review_status || clue.grade_status}</b>
            </div>
          </div>
          </div>
          <div className="v2-drawer-foot">
            <button
              type="button"
              className="v2-btn is-primary"
              disabled={reviewPending || clue.grade_status !== "pending"}
              onClick={() => {
                void runReview();
              }}
            >
              {clue.grade_status === "pending" ? (reviewPending ? "处理中…" : level === 1 ? "签收" : "标记复核") : "已处理"}
            </button>
            <button type="button" className="v2-btn" onClick={() => void playAudio("clue", audioUrl(clue.clue_id))}>
              {playingKey === "clue" ? "停止回听" : "回听音频"}
            </button>
            <button type="button" className="v2-btn" onClick={copyTrace} title={traceText || undefined}>
              复制 trace
            </button>
          </div>
          {actionError ? <div className="v2-warn">复核失败：{actionError}</div> : null}
          {loading ? <div className="v2-note">解释数据加载中…</div> : null}
        </div>
      </div>
    </section>
  );
}
