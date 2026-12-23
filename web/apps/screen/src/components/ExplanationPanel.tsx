import { formatTs } from "@wscf/shared";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { describeAudioPlaybackError } from "../lib/audio";
import {
  CLUE_STATUS_META,
  contextRoleLabel,
  isCurrentContextRole,
  riskMetaOf,
} from "../lib/clues";
import {
  factorShares,
  relatedRoleLabel,
  resolveMessageAudioUrl,
  summarizeFactors,
  type ModelCommittee,
  type RelatedMessage,
  type RelatedPayload,
} from "../lib/related";
import { LevelBadge } from "./LevelBadge";
import "../styles/related.css";

export interface ExplanationPanelProps {
  /** 当前选中线索（必填；shell 负责在关闭时清空选中）。 */
  clueId: string;
  /** useClueRelated 的 data；null 表示无数据（加载中 / 接口未就绪 / 旧规则线索）。 */
  data: RelatedPayload | null;
  loading: boolean;
  /** 可选：useClueRelated 的 error，传入后展示错误态。 */
  error?: string | null;
  /** 关闭面板（shell 恢复全部消息）。 */
  onClose: () => void;
  /** 可选：某条相关消息开始播放时的回调（shell 可据此高亮中间列；音频由本面板播放）。 */
  onPlayMessage?: (messageId: number | string) => void;
  /** 可选：传入后展示「刷新」按钮。 */
  onRefresh?: () => void;
}

/**
 * 底部判级解释面板（契约 §F）：
 *   判断摘要 + 双模型委员会结论（7B/4B/一致性/原文引用）+ 因素权重占比
 *   （条形 + 百分比）+ context_refs + 相关消息逐条播放 + 关闭。
 *
 * 数据全部来自 GET /api/clues/{id}/related（useClueRelated）；不自行拼接口，
 * 失败 / 空数据 / 脏字段一律降级成可读文案，不抛异常。
 */
export function ExplanationPanel({
  clueId,
  data,
  loading,
  error,
  onClose,
  onPlayMessage,
  onRefresh,
}: ExplanationPanelProps) {
  const [playingId, setPlayingId] = useState<string | null>(null);
  const [audioError, setAudioError] = useState<string | null>(null);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioFailedRef = useRef(false);

  /** 停止并释放当前音频（再次点击 / 播放结束 / 切换线索 / 卸载共用）。 */
  const stopAudio = useCallback(() => {
    const element = audioRef.current;
    if (element) {
      element.onplaying = null;
      element.onended = null;
      element.onerror = null;
      element.pause();
      element.removeAttribute("src");
      element.load();
    }
    audioRef.current = null;
    setPlayingId(null);
  }, []);

  useEffect(() => stopAudio, [stopAudio]);

  // 切换线索：立刻停掉上一条音频并清空错误，避免串音。
  useEffect(() => {
    stopAudio();
    setAudioError(null);
  }, [clueId, stopAudio]);

  const handlePlay = useCallback(
    (message: RelatedMessage) => {
      if (!message.audio_available) return;
      if (playingId === message.message_id) {
        stopAudio();
        return;
      }
      stopAudio();
      audioFailedRef.current = false;
      setAudioError(null);
      setPlayingId(message.message_id); // 点击即进「播放中」，缓冲期间可再次点击停止
      const element = new Audio(resolveMessageAudioUrl(message, data, clueId));
      audioRef.current = element;
      element.onplaying = () => setPlayingId(message.message_id);
      element.onended = () => stopAudio();
      element.onerror = () => reportAudioFailure();
      element.play().catch(() => reportAudioFailure());
      onPlayMessage?.(message.message_id);

      function reportAudioFailure() {
        if (audioFailedRef.current) return;
        audioFailedRef.current = true;
        stopAudio();
        void describeAudioPlaybackError(clueId).then(setAudioError);
      }
    },
    [clueId, data, onPlayMessage, playingId, stopAudio],
  );

  const clue = data?.clue ?? null;
  const risk = clue ? riskMetaOf(clue) : null;
  const statusMeta = clue ? CLUE_STATUS_META[clue.grade_status] : null;
  const shares = data ? factorShares(data.factors) : [];
  const sortedShares = [...shares].sort((a, b) => b.share - a.share);
  const summaryText = (clue?.chair_summary ?? "").trim();
  const synthesizedSummary = summaryText || !data ? "" : summarizeFactors(data.factors);
  const summary = summaryText || synthesizedSummary;
  const summaryHint = summaryText
    ? "判级摘要"
    : synthesizedSummary
      ? "依据权重最高的因子汇总"
      : "";
  const committee = data?.committee ?? null;

  return (
    <section
      className="exp-panel"
      aria-label="线索判级解释"
    >
      <header className="exp-head">
        <div className="exp-head-main">
          <span className="exp-title">
            <span className="exp-title-dot" aria-hidden="true" />
            判级解释
          </span>
          <div className="exp-meta">
            {clue ? <LevelBadge level={clue.level} size="sm" tone="clue" /> : null}
            {clue && risk ? (
              <span className="exp-risk" style={{ color: risk.color }}>
                {risk.label}
              </span>
            ) : null}
            {clue ? (
              <span className="exp-who">
                {clue.inmate_name || "未知犯人"}
                {clue.room ? " · " + clue.room : ""}
              </span>
            ) : null}
            {clue && clue.ts > 0 ? (
              <span className="exp-time">{formatTs(clue.ts, false)}</span>
            ) : null}
            {clue && statusMeta && clue.grade_status !== "pending" ? (
              <span
                className="exp-status"
                style={{
                  color: statusMeta.color,
                  background: statusMeta.bg,
                  borderColor: statusMeta.border,
                }}
              >
                {statusMeta.label}
              </span>
            ) : null}
            <span className="exp-clue-id" title={"线索 " + clueId}>
              {clueId}
            </span>
          </div>
        </div>
        <div className="exp-actions">
          {onRefresh ? (
            <button
              type="button"
              className="exp-btn"
              onClick={onRefresh}
              disabled={loading}
              title="重新获取该线索的解释数据"
            >
              {loading ? "刷新中…" : "刷新"}
            </button>
          ) : null}
          <button
            type="button"
            className="exp-btn exp-btn--close"
            onClick={onClose}
            title="关闭解释面板，恢复全部消息"
          >
            关闭
          </button>
        </div>
      </header>

      <div className={"exp-body" + (loading || (!data && !error) || error ? " exp-body--state" : "")}>
        {loading ? (
          <StateBlock kind="loading" title="正在加载判级解释…" detail="读取该线索的因素占比与相关消息" />
        ) : error ? (
          <StateBlock kind="error" title="解释数据加载失败" detail={error} />
        ) : !data ? (
          <StateBlock
            kind="empty"
            title="暂无可用的解释数据"
            detail="该线索可能来自旧规则，或解释接口尚未就绪"
          />
        ) : (
          <>
            <div className="exp-col exp-col--left">
              <Section title="判断摘要" hint={summaryHint}>
                {summary ? (
                  <p className="exp-summary">{summary}</p>
                ) : (
                  <p className="exp-muted">（该线索暂无判断摘要）</p>
                )}
              </Section>

              <Section title="模型结论" hint={committee ? "7B + 4B 委员会" : undefined}>
                <CommitteeBlock committee={committee} />
              </Section>

              <Section
                title="因素占比"
                hint={sortedShares.length > 0 ? sortedShares.length + " 项" : undefined}
              >
                {sortedShares.length > 0 ? (
                  sortedShares.map((item, index) => (
                    <div
                      className={"exp-factor" + (index === 0 ? " exp-factor--top" : "")}
                      key={item.factor + "-" + index}
                      title={item.detail || item.label}
                    >
                      <div className="exp-factor-head">
                        <span className="exp-factor-label">{item.label || item.factor}</span>
                        <span className="exp-factor-pct">{Math.round(item.share)}%</span>
                      </div>
                      <div
                        className="exp-factor-bar"
                        role="img"
                        aria-label={(item.label || item.factor) + " 权重占比 " + Math.round(item.share) + "%"}
                      >
                        <span
                          className="exp-factor-fill"
                          style={{ width: Math.min(100, Math.max(2, item.share)) + "%" }}
                        />
                      </div>
                      {item.detail ? <div className="exp-factor-detail">{item.detail}</div> : null}
                    </div>
                  ))
                ) : (
                  <p className="exp-muted">（暂无权重要素）</p>
                )}
              </Section>
            </div>

            <div className="exp-col exp-col--right">
              <Section
                title="相关消息"
                hint={
                  data.messages.length > 0
                    ? data.messages.length + " 条 · 触发/证据"
                    : undefined
                }
              >
                {data.messages.length > 0 ? (
                  data.messages.map((message, index) => {
                    const playing = playingId === message.message_id;
                    return (
                      <div
                        key={message.message_id + "-" + index}
                        className={
                          "exp-msg exp-msg--" + message.role + (playing ? " exp-msg--playing" : "")
                        }
                      >
                        <span className={"exp-msg-role exp-msg-role--" + message.role}>
                          {relatedRoleLabel(message.role)}
                        </span>
                        {message.ts > 0 ? (
                          <span className="exp-msg-time">{formatTs(message.ts, false)}</span>
                        ) : null}
                        <span className="exp-msg-text">{message.text || "（空消息）"}</span>
                        <button
                          type="button"
                          className={"exp-play" + (playing ? " active" : "")}
                          disabled={!message.audio_available}
                          aria-pressed={playing}
                          title={
                            !message.audio_available
                              ? "该消息没有音频片段"
                              : playing
                                ? "停止播放"
                                : "播放该消息对应的音频片段（边缘保留 7 天）"
                          }
                          onClick={() => handlePlay(message)}
                        >
                          {!message.audio_available ? "无音频" : playing ? "停止" : "播放"}
                        </button>
                      </div>
                    );
                  })
                ) : (
                  <p className="exp-muted">（该线索没有可定位的相关消息）</p>
                )}
                {audioError ? <div className="exp-audio-error">音频不可用：{audioError}</div> : null}
              </Section>

              <Section
                title="上下文参考"
                hint={data.context_refs.length > 0 ? data.context_refs.length + " 条" : undefined}
              >
                {data.context_refs.length > 0 ? (
                  data.context_refs.map((ref, index) => (
                    <div
                      key={index}
                      className={
                        "exp-context-row" + (isCurrentContextRole(ref.role) ? " current" : "")
                      }
                    >
                      <span className="exp-context-role">{contextRoleLabel(ref.role)}</span>
                      {ref.ts !== null && ref.ts > 0 ? (
                        <span className="exp-context-time">{formatTs(ref.ts, false)}</span>
                      ) : null}
                      <span className="exp-context-text">{ref.text || "（空）"}</span>
                    </div>
                  ))
                ) : (
                  <p className="exp-muted">（无上下文引用）</p>
                )}
              </Section>
            </div>
          </>
        )}
      </div>
    </section>
  );
}

/**
 * 双模型委员会结论（7B / 4B / 是否一致 / 原文引用）。
 * committee 为 null（旧线索 / 无 semantic evidence / 字段漂移）时只显示降级文案。
 */
function CommitteeBlock({ committee }: { committee: ModelCommittee | null }) {
  if (!committee) {
    return <p className="exp-muted">（该线索未包含双模型结论）</p>;
  }
  const consistency = committee.consistent;
  const consistencyText =
    consistency === true ? "一致" : consistency === false ? "不一致" : "仅单模型";
  const consistencyTone =
    consistency === true ? "match" : consistency === false ? "diverge" : "unknown";
  return (
    <div className="exp-committee">
      <div className="exp-committee-row">
        <span className="exp-committee-label">7B 结论</span>
        <span className={"exp-committee-value" + (committee.primary ? "" : " is-muted")}>
          {committee.primary ?? "未提供"}
        </span>
      </div>
      <div className="exp-committee-row">
        <span className="exp-committee-label">4B 结论</span>
        <span className={"exp-committee-value" + (committee.secondary ? "" : " is-muted")}>
          {committee.secondary ?? "未提供"}
        </span>
      </div>
      <div className="exp-committee-row">
        <span className="exp-committee-label">是否一致</span>
        <span className={"exp-committee-tag exp-committee-tag--" + consistencyTone}>
          {consistencyText}
        </span>
      </div>
      {consistency === false ? (
        <div className="exp-committee-note" role="note">
          模型分歧，建议人工复核
        </div>
      ) : null}
      <div className="exp-committee-quote">
        <span className="exp-committee-label">原文引用</span>
        <span className={"exp-committee-quote-text" + (committee.quote ? "" : " is-muted")}>
          {committee.quote ? "「" + committee.quote + "」" : "（无可用原文引用）"}
        </span>
      </div>
    </div>
  );
}

function Section({
  title,
  hint,
  children,
}: {
  title: string;
  hint?: string;
  children: ReactNode;
}) {
  return (
    <section className="exp-section">
      <div className="exp-section-head">
        <span className="exp-section-title">{title}</span>
        {hint ? <span className="exp-section-hint">{hint}</span> : null}
      </div>
      <div className="exp-section-body">{children}</div>
    </section>
  );
}

function StateBlock({
  kind,
  title,
  detail,
}: {
  kind: "loading" | "error" | "empty";
  title: string;
  detail?: string;
}) {
  return (
    <div className={"exp-state exp-state--" + kind}>
      <div className="exp-state-title">{title}</div>
      {detail ? <div className="exp-state-detail">{detail}</div> : null}
    </div>
  );
}
