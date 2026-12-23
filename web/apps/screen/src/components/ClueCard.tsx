import {
  formatTs,
  type ExplainV1,
  type Level,
  type MergedMessage,
} from "@wscf/shared";
import { Fragment, memo, useState, type CSSProperties, type ReactNode } from "react";
import { riskDirViewsOf, riskMetaOf, riskTitleOf, type ClueItem } from "../lib/clues";
import {
  cardDegradationOf,
  type CapabilityMap,
  type CardDegradation,
} from "../lib/degradation";
import {
  aiCardView,
  aiUnavailableOf,
  evidenceStrengthOf,
  explainPlanFlag,
  isMergedClue,
  levelOf,
  mergedContextRows,
  mergedLevelText,
  mergedMessageCount,
  parseDialogAnnotation,
  reasonModelOf,
  reasonStandardOf,
  toneOf,
} from "../lib/explain";
import { sceneCardBadge, sceneOfExplain, sceneTooltip } from "../lib/scene";

interface Props {
  clue: ClueItem;
  explain: ExplainV1 | null;
  /** 能力开关（AI-6）：明确关闭的服务 → 卡片降级角标 / 隐藏已关闭模块；null = 未知（旧后端，不降级）。 */
  capabilities: CapabilityMap | null;
  /** 每秒更新的当前时间（L1 签收倒计时 / 窗口覆盖展示用）。 */
  now: number;
  selected: boolean;
  onSelect: (clueId: string) => void;
  onReview: (clueId: string, status?: "reviewed" | "closed") => Promise<void>;
}

function escapePercent(value: number): number {
  return Math.max(0, Math.min(100, Math.round(value)));
}

/** 原文命中短语高亮：按 fast_path.matched_phrase 精确切分，不用正则（短语可能含特殊字符）。 */
function highlightPhrase(text: string, phrase: string | null | undefined): ReactNode {
  const source = String(text || "");
  const target = String(phrase || "");
  if (!source) return "—";
  if (!target || !source.includes(target)) return source;
  const nodes: ReactNode[] = [];
  let cursor = 0;
  let index = source.indexOf(target, cursor);
  let key = 0;
  while (index >= 0) {
    if (index > cursor) nodes.push(source.slice(cursor, index));
    nodes.push(<mark key={"m" + key}>{target}</mark>);
    key += 1;
    cursor = index + target.length;
    index = source.indexOf(target, cursor);
  }
  if (cursor < source.length) nodes.push(source.slice(cursor));
  return nodes;
}

/**
 * 合并时间线附加信息（AI-6）：情绪部分受 emotionOff 控制、声学部分受 acousticOff 控制；
 * 二者都关闭（或都没有数据）时返回 null，避免渲染只剩空壳的 v2-merged-extra。
 */
function mergedExtraOf(message: MergedMessage, deg: CardDegradation): ReactNode {
  const emotionText = !deg.emotionOff && message.emotion ? "情绪 " + message.emotion : "";
  const tags = message.acoustic_tags ?? [];
  const acousticText = !deg.acousticOff && tags.length > 0 ? "声学 " + tags.join(" / ") : "";
  if (!emotionText && !acousticText) return null;
  return (
    <span className="v2-merged-extra">
      {[emotionText, acousticText].filter(Boolean).join(" · ")}
    </span>
  );
}

/** 卡片 chip：文案 + 是否「预谋」（P2-8 单独高亮，不与普通标记混色）。 */
interface CardChip {
  label: string;
  plan?: boolean;
}

/**
 * 卡片 chip（2026-12-15 去规则化）：只保留业务语义标签。
 * - 保留：预谋（P2）、合并（P1-1）、AI 批注状态；
 * - 移除：快通道 / 封顶 / 语境兜底 / 语境拦截 / 冷却 / 窗口退化等规则细节
 *   （这些规则命中改由「历史记录 → 规则命中」查看，不占大屏卡片）。
 */
function buildChips(explain: ExplainV1 | null): CardChip[] {
  if (!explain) return [];
  const chips: CardChip[] = [];
  // P2-8：预谋是 explain.plan 标记（不是独立 risk_dir），只有明确 true 才展示。
  if (explainPlanFlag(explain)) chips.push({ label: "预谋", plan: true });
  const annotation = parseDialogAnnotation(explain);
  if (annotation?.status === "pending") chips.push({ label: "AI 批注中…" });
  else if (annotation?.status === "ready" && annotation.valid) chips.push({ label: "AI 批注已就绪" });
  // §1.4：批注失败明确标「不可用」，不展示伪造批注内容；旧线索无批注（null）不加 chip。
  else if (annotation?.status === "failed") chips.push({ label: "AI 批注不可用" });
  // §1.2：合并 chip 与合并徽标/时间线同用 isMergedClue 判据，不按 merged_messages 条数猜测合并。
  if (isMergedClue(explain)) chips.push({ label: "合并" });
  return chips;
}

/** 一句话摘要：后端 measures.text 优先，旧线索退回 chair_summary（不前端拼）。 */
function summaryOf(clue: ClueItem, explain: ExplainV1 | null): string {
  return String(explain?.measures?.text || clue.chair_summary || "");
}

/** 原文：explain.raw_text 优先；旧线索退回 context_refs 的当前句/首句。 */
function rawTextOf(clue: ClueItem, explain: ExplainV1 | null): string {
  if (explain?.raw_text) return explain.raw_text;
  const current =
    clue.context_refs.find((item) => item.role === "current") ??
    clue.context_refs[0];
  return current?.text ?? clue.chair_summary ?? "";
}

function gradeLabel(level: Level | null, explain: ExplainV1 | null): string {
  const grade = explain?.grade;
  if (grade) return grade;
  return level ? "L" + level : "—";
}

/**
 * 线索卡（P-002 §5.3 卡片解剖 6 行）：
 * 等级色条/时间/监室犯人 → 原文高亮 → 一句话摘要 → 标记 chips → 置信度/耗时/双模型 → L1 倒计时签收 / L2 复核 / L3 留档。
 * 全部内容来自 explain（缺失时只做字段级降级），禁止写死案例文案。
 */
function ClueCardImpl({
  clue,
  explain,
  capabilities,
  now,
  selected,
  onSelect,
  onReview,
}: Props) {
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const level = levelOf(clue, explain);
  const tone = toneOf(level);
  const chips = buildChips(explain);
  /** AI-6 降级矩阵（接口合同 §8）：规则-only / 无转写角标 + 关闭模块隐藏；unknown 一律 false。 */
  const deg = cardDegradationOf(explain, capabilities);
  /** §1.4 AI 不可用：模型理由被隐藏 / 语义服务明确不可用；与「LLM 关闭」降级角标并存，不互斥。 */
  const aiUnavailable = aiUnavailableOf(explain);
  /** R4：AI 角标四态 + 默认展示（结论/引用/理由/置信度）；7B/4B 对照只在抽屉。 */
  const ai = aiCardView(clue, explain, level);
  const phrase = ai.evidence_quote ?? explain?.fast_path?.matched_phrase ?? null;
  const raw = rawTextOf(clue, explain);
  const summary = summaryOf(clue, explain);
  /** P1-10：例外卡角标「家属通话·例外」；未识别卡「场景未识别」；场景内正常卡不出角标。 */
  const scene = sceneOfExplain(explain);
  const sceneBadge = sceneCardBadge(scene);
  /** P2-7/P2-11：风险方向七类色；未知/缺失降级 danger（不崩，不伪造具体方向）。 */
  const risk = riskMetaOf(clue);
  const riskTitle = riskTitleOf(clue, risk);
  /**
   * §1.1 多风险：主方向（core.clues.risk_dir 高亮）+ 次方向（只做解释展示，弱化）。
   * 单方向 / 旧线索无 risk_dirs 时保持原单 pill DOM 不变（截图断言零回归）。
   */
  const riskViews = riskDirViewsOf(clue, explain);
  const riskPrimary = riskViews.length > 0 ? riskViews[0] : null;
  const riskMulti = riskViews.length >= 2 && riskPrimary !== null;
  /** 多方向外层 tooltip = 单方向 tooltip（与旧 title 一致）+ 逐次方向「不参与判级」说明。 */
  const riskMultiTitle = riskMulti
    ? riskTitle +
      riskViews
        .slice(1)
        .map((view) => " · 次方向：" + view.label + "（不参与判级）")
        .join("")
    : riskTitle;
  /** 判级标准 v2 / S3：卡片显示「证据：高/中/低」；旧线索无字段显示「—」（不伪造）。 */
  const evidence = evidenceStrengthOf(explain);
  const evidenceTitle = evidence
    ? evidence.hint + "（判级标准 " + (explain?.standard_version || "v2") + "）"
    : explain?.standard_version === "v2"
      ? "判级标准 v2 线索未标注证据强度（confidence_strength 缺失或 unknown），按「—」降级"
      : "旧线索无证据强度字段（判级标准 v1）；v2 线索由 explain.confidence_strength 下发高/中/低";
  /** 修复 B：卡片主理由 = 标准理由；模型理由只放 tooltip（次要，不占正文）。 */
  const standardReason = reasonStandardOf(explain);
  const modelReason = reasonModelOf(explain);
  const cardReason = standardReason || ai.reason;
  const cardReasonTitle = modelReason && modelReason !== standardReason ? "模型补充：" + modelReason : undefined;

  /** P1-1 合并卡：并列显示，单条卡不删不改级；旧线索无 merged_from 时按普通卡渲染。 */
  const [expandedMerged, setExpandedMerged] = useState(false);
  /**
   * §1.2 合并开关：merge.enabled=false 后后端不产生 corrections.merged / context.merged_from，
   * 前端不做任何本地合并合成 → 自然不再出合并卡；旧数据仍有 merged_from 时照常显示（兼容）。
   */
  const merged = isMergedClue(explain);
  const mergedMessages = clue.merged_messages ?? [];
  const mergedCount = mergedMessageCount(clue, explain);
  const mergedLevels = merged ? mergedLevelText(explain) : "";
  const compactMergedMessages = mergedMessages.slice(0, 5);
  /** merged_messages 未落库时：用 merged_from 数量 + context_refs 文本兜底，不静默空时间线。 */
  const mergedFallback = merged && mergedMessages.length === 0;
  const fallbackMergedRows = mergedFallback ? mergedContextRows(clue, 5) : [];
  const fallbackMergedRowsAll = mergedFallback ? mergedContextRows(clue, 50) : [];
  const displayMergedCount = mergedFallback
    ? Math.max(mergedCount, fallbackMergedRowsAll.length)
    : mergedCount;

  const signTimeout = Number(explain?.measures?.sign_timeout_sec || 60);
  const elapsed = Math.max(0, (now - clue.ts) / 1000);
  const remaining = Math.max(0, Math.ceil(signTimeout - elapsed));
  const countdownPercent = escapePercent((remaining / Math.max(1, signTimeout)) * 100);
  const needSign =
    level === 1 && explain?.measures?.sign_required !== false && clue.grade_status === "pending";

  const runAction = async (): Promise<void> => {
    if (busy) return;
    setBusy(true);
    setActionError(null);
    try {
      await onReview(clue.clue_id, "reviewed");
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "操作失败，请重试");
    } finally {
      setBusy(false);
    }
  };

  const stop = (event: { stopPropagation: () => void }): void => {
    event.stopPropagation();
  };

  return (
    <div
      className={
        "v2-card v2-card--" +
        tone +
        " v2-card--ai" +
        (merged ? " v2-card--merged" : "") +
        (selected ? " is-selected" : "")
      }
      data-ai-state={ai.state}
      role="button"
      tabIndex={0}
      aria-label={gradeLabel(level, explain) + " 线索 " + clue.clue_id}
      onClick={() => onSelect(clue.clue_id)}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onSelect(clue.clue_id);
        }
      }}
    >
      <div className="v2-card-top v2-card-seg v2-card-seg--head">
        <span className="v2-badge" data-tone={tone}>
          {gradeLabel(level, explain)}
        </span>
        {deg.rulesOnly ? (
          <span
            className="v2-degrade-badge"
            data-kind="rules-only"
            title="LLM 服务离线：按规则 L1/L2/L3 判级，场景退化为护栏（接口合同 §8）"
          >
            规则判级（无 LLM）
          </span>
        ) : null}
        {deg.noTranscript ? (
          <span
            className="v2-degrade-badge"
            data-kind="no-transcript"
            title="ASR 服务离线：无转写证据，KWS/AED 最高 L2（接口合同 §8）"
          >
            无转写证据
          </span>
        ) : null}
        {aiUnavailable ? (
          <span
            className="v2-degrade-badge"
            data-kind="ai-unavailable"
            title="AI 不可用：模型未返回或理由被隐藏，卡片按规则标准理由展示，不伪造批注"
          >
            AI 不可用
          </span>
        ) : null}
        {merged ? (
          <span className="v2-merge-badge">
            {displayMergedCount > 0 ? "合并 " + displayMergedCount + " 条" : "合并卡"}
          </span>
        ) : null}
        <span className="v2-ai-badge" data-state={ai.state} title={ai.title}>
          {ai.badge}
        </span>
        {sceneBadge ? (
          <span
            className="v2-scene-badge"
            data-state={scene?.state ?? "unknown"}
            title={sceneTooltip(scene) ?? undefined}
          >
            {sceneBadge}
          </span>
        ) : null}
        {riskMulti && riskPrimary ? (
          <span
            className="v2-card-risk is-multi"
            data-risk={riskPrimary.known ? (riskPrimary.dir ?? "danger") : "danger"}
            data-risk-known={riskPrimary.known ? "1" : "0"}
            data-risk-count={riskViews.length}
            title={riskMultiTitle}
          >
            {riskViews.map((view, index) => (
              <Fragment key={view.dir + "-" + index}>
                {index > 0 ? <span className="v2-risk-sep">/</span> : null}
                <span
                  className={
                    "v2-risk-dir" + (view.primary ? " is-primary" : " is-secondary")
                  }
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
                      ? "风险方向（主判）：" + view.label
                      : "次风险方向：" +
                        view.label +
                        "（解释用，不参与判级；主判仍为 " +
                        riskPrimary.label +
                        "）"
                  }
                >
                  {view.label}
                </span>
              </Fragment>
            ))}
          </span>
        ) : (
          <span
            className="v2-card-risk"
            data-risk={risk.known ? (risk.dir ?? "danger") : "danger"}
            data-risk-known={risk.known ? "1" : "0"}
            style={{
              color: risk.color,
              borderColor: risk.color + "59",
              background: risk.color + "12",
            }}
            title={riskTitle}
          >
            {risk.label}
          </span>
        )}
        <span
          className="v2-evidence"
          data-strength={evidence?.strength ?? "unknown"}
          title={evidenceTitle}
        >
          证据：{evidence?.label ?? "—"}
        </span>
        {clue.room || clue.inmate_name ? (
          <span className="v2-mut">
            {[clue.room, clue.inmate_name].filter(Boolean).join(" · ")}
          </span>
        ) : null}
        <span className="v2-card-ts">{formatTs(clue.ts, false)}</span>
      </div>

      {/* R5：卡片三段式 · 中段（原文 + 摘要 + 合并时间线） */}
      <div className="v2-card-seg v2-card-seg--body">
      {/* AI-6：ASR 关闭且原文为空时隐藏「」引用行，避免只剩空壳。 */}
      {deg.noTranscript && !raw.trim() ? null : (
        <div className="v2-card-quote">「{highlightPhrase(raw, phrase)}」</div>
      )}
      {/* R4：AI 推理链 —— 引用高亮（上一行）→ 理由 → 结论；240ms 三段动效由 CSS 控制 */}
      <div className="v2-ai-block" data-state={ai.state}>
        {ai.state === "reviewing" ? (
          <>
            <div className="v2-ai-reason">AI 复核中…（异步，不阻塞告警）</div>
            <div className="v2-ai-conclusion">
              <span className="v2-ai-label">结论</span>
              <b>复核中</b>
              {ai.evidence_quote ? (
                <span className="v2-ai-quote">引用「{ai.evidence_quote}」</span>
              ) : null}
              <span className="v2-ai-conf">置信 —</span>
            </div>
          </>
        ) : (
          <>
            <div className="v2-ai-reason" title={cardReasonTitle ?? ai.reason}>
              理由：{cardReason}
            </div>
            <div className="v2-ai-conclusion">
              <span className="v2-ai-label">结论</span>
              <b>{ai.conclusion}</b>
              {ai.evidence_quote ? (
                <span className="v2-ai-quote">引用「{ai.evidence_quote}」</span>
              ) : null}
              <span className="v2-ai-conf">
                {ai.confidence === null ? "置信 —" : "置信 " + ai.confidence + "%"}
              </span>
              {ai.latency_ms !== null ? (
                <span className="v2-ai-lat">{Math.round(ai.latency_ms)}ms</span>
              ) : null}
            </div>
          </>
        )}
      </div>
      {merged ? <div className="v2-merged-levels">{mergedLevels}</div> : null}
      {summary ? <div className="v2-card-sum">{summary}</div> : null}

      {merged ? (
        <div className="v2-merged-timeline">
          {mergedFallback ? (
            <>
              <div className="v2-merged-fallback">原始消息未落库，展示上下文</div>
              {(expandedMerged ? fallbackMergedRowsAll : fallbackMergedRows).map((row) => (
                <div key={row.key} className="v2-merged-row">
                  <span className="v2-merged-ts">
                    {row.ts !== null ? formatTs(row.ts, false) : "—"}
                  </span>
                  <span className="v2-merged-text" title={row.text}>
                    {row.text}
                  </span>
                  <span className="v2-merged-tag">{row.label}</span>
                </div>
              ))}
              {fallbackMergedRowsAll.length === 0 ? (
                <div className="v2-note">上下文为空，无法还原原始消息。</div>
              ) : null}
              {fallbackMergedRowsAll.length > fallbackMergedRows.length ? (
                <button
                  type="button"
                  className="v2-merged-toggle"
                  onClick={(event) => {
                    stop(event);
                    setExpandedMerged((value) => !value);
                  }}
                >
                  {expandedMerged ? "收起" : "展开 " + fallbackMergedRowsAll.length + " 条上下文"}
                </button>
              ) : null}
            </>
          ) : (
            <>
              {(expandedMerged ? mergedMessages : compactMergedMessages).map((message, index) => (
                <div
                  key={(message.message_id ?? "m") + "-" + index}
                  className="v2-merged-row"
                  data-risk={message.level ?? ""}
                >
                  <span className="v2-merged-ts">{formatTs(message.ts, false)}</span>
                  <span className="v2-merged-text" title={message.text}>
                    {message.text}
                  </span>
                  <span className="v2-merged-tag">
                    {message.category_zh ||
                      message.category ||
                      (message.level ? "L" + message.level : "—")}
                  </span>
                  {expandedMerged ? mergedExtraOf(message, deg) : null}
                </div>
              ))}
              <button
                type="button"
                className="v2-merged-toggle"
                onClick={(event) => {
                  stop(event);
                  setExpandedMerged((value) => !value);
                }}
              >
                {expandedMerged ? "收起" : "展开 " + mergedMessages.length + " 条原始消息"}
              </button>
            </>
          )}
        </div>
      ) : null}
      </div>

      {/* R5：卡片三段式 · 末段（chips + 动作/状态） */}
      <div className="v2-card-seg v2-card-seg--foot">
      {chips.length > 0 ? (
        <div className="v2-chips">
          {chips.map((chip, index) => (
            <span
              key={chip.label}
              className={
                "v2-chip" +
                (index === 0 ? " is-hot" : "") +
                (chip.plan ? " is-plan" : "")
              }
            >
              {chip.label}
            </span>
          ))}
        </div>
      ) : null}

      <div className="v2-card-foot">
        {needSign ? (
          <button
            type="button"
            className="v2-sign"
            style={{ "--v2-sign": countdownPercent + "%" } as CSSProperties}
            disabled={busy || remaining === 0}
            onClick={(event) => {
              stop(event);
              void runAction();
            }}
            title={"60 秒签收倒计时，剩余 " + remaining + " 秒"}
          >
            <span>{busy ? "..." : remaining > 0 ? remaining + "s" : "超时"}</span>
          </button>
        ) : clue.grade_status === "pending" && level === 2 ? (
          <button
            type="button"
            className="v2-action"
            disabled={busy}
            onClick={(event) => {
              stop(event);
              void runAction();
            }}
          >
            {busy ? "复核中…" : "复核"}
          </button>
        ) : (
          <span className="v2-status-tag">
            {clue.grade_status === "pending" ? "留档" : clue.grade_status === "reviewed" ? "已复核" : "已关闭"}
          </span>
        )}
      </div>
      {actionError ? <div className="v2-card-error">{actionError}</div> : null}
      </div>
    </div>
  );
}

/** 只有 L1 待签收卡需要每秒刷新倒计时；其余卡片忽略 now，避免整栏每秒重渲染。 */
function needsClock(clue: ClueItem, explain: ExplainV1 | null): boolean {
  if (clue.grade_status !== "pending") return false;
  if (levelOf(clue, explain) !== 1) return false;
  return explain?.measures?.sign_required !== false;
}

/**
 * R5 性能：memo 化线索卡。
 * clue/explain/selected 不变且不需要倒计时时跳过重渲染（TriageBoard 每秒带着新 now 重渲染）。
 * capabilities 引用变化必须重渲染（降级角标 / 模块隐藏跟随能力开关）。
 */
export const ClueCard = memo(ClueCardImpl, (prev, next) => {
  if (prev.clue !== next.clue || prev.explain !== next.explain) return false;
  if (prev.capabilities !== next.capabilities) return false;
  if (prev.selected !== next.selected) return false;
  if (
    prev.onSelect !== next.onSelect ||
    prev.onReview !== next.onReview
  ) {
    return false;
  }
  if (prev.now === next.now) return true;
  return !needsClock(next.clue, next.explain);
});
