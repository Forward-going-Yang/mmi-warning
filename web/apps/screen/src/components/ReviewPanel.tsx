import { apiGet, apiPost } from "@wscf/shared";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { describeApiError } from "../lib/apiError";
import { describeAudioError } from "../lib/audio";
import { SingleAudioPlayer, type AudioElementLike } from "../lib/audioPlayer";
import {
  REVIEW_DECISION_OPTIONS,
  REVIEW_KIND_FILTER_OPTIONS,
  REVIEW_NO_AI_TEXT,
  REVIEW_NO_CLUE_TEXT,
  REVIEW_NOTE_MAX,
  REVIEW_STATUS_FILTER_OPTIONS,
  REVIEW_TAG_FILTER_OPTIONS,
  buildReviewDetailPath,
  buildReviewSubmitBody,
  buildReviewSubmitPath,
  buildReviewsPath,
  createDefaultReviewFilters,
  formatReviewClock,
  formatReviewConfidence,
  formatReviewDateTime,
  formatReviewNumber,
  formatReviewPercent,
  mergeReviewItems,
  normalizeReviewDetail,
  normalizeReviewList,
  parseReviewDateInput,
  reviewActionImpact,
  reviewActionShortImpact,
  reviewAiAvailable,
  reviewAiHasContent,
  reviewAiLevelHintLabel,
  reviewCellOptions,
  reviewClueRiskTitle,
  reviewClueRiskViews,
  reviewDateInputValue,
  reviewDecisionLabel,
  reviewDetailTitle,
  reviewDetailWho,
  reviewEmotionDimRows,
  reviewEmotionLevelLabel,
  reviewGradeStatusLabel,
  reviewHasRecord,
  reviewImpactSummary,
  reviewInmateOptions,
  reviewItemKey,
  reviewItemLevelLabel,
  reviewItemStatusLabel,
  reviewItemText,
  reviewItemWho,
  reviewMachineSummary,
  reviewKindLabel,
  reviewPushStatusLabel,
  reviewSubmitSuccessText,
  type ReviewDecision,
  type ReviewDetail,
  type ReviewFilters,
  type ReviewItem,
  type ReviewKind,
  type ReviewSeed,
} from "../lib/review";
import { predictFineEmotion, type FineEmotionLabel } from "../lib/fineEmotion";
import type { TreeArea } from "../lib/screenTree";
import { FineEmotionTag } from "./FineEmotionTag";

interface Props {
  /** 打开时选中的复核项；null = 只打开列表（顶部总入口）。 */
  seed: ReviewSeed | null;
  /** 左树（监室/犯人下拉数据源；接口失败时为空数组也能用）。 */
  tree: readonly TreeArea[];
  /** 返回大屏（按钮 / ESC）。 */
  onClose: () => void;
  /** 复核提交成功后通知 App 刷新线索/KPI/消息。 */
  onChanged?: () => void;
}

/** 细标签（8 类，单标签）：用于列表/详情；只展示标签，不展示分数/置信度。 */
function reviewFineLabelForItem(item: ReviewItem): FineEmotionLabel {
  return predictFineEmotion({
    text: item.text,
    emotion: item.emotion,
    emotionScore: item.emotion_score,
    detail: null,
  }).label;
}

function reviewFineLabelForDetail(detail: ReviewDetail | null | undefined): FineEmotionLabel {
  if (!detail) return "平静";
  const emo = detail.emotion;
  const prev = (detail.messages ?? [])
    .filter((message) => message.ts < detail.ts && message.text)
    .sort((a, b) => a.ts - b.ts)
    .map((message) => message.text)
    .slice(-2);
  return predictFineEmotion(
    {
      text: detail.transcript,
      emotion: emo?.label,
      emotionScore: emo?.deviation,
      detail: emo
        ? {
            level: emo.level,
            deviation: emo.deviation,
            dims: emo.dims,
          }
        : null,
    },
    { prev },
  ).label;
}

/** 列表项主标签：L1 立即处置 / L2 需关注 / 情绪 · 细标签（列表一眼扫读用）。 */
function reviewItemBadgeText(item: ReviewItem): string {
  if (item.kind === "emotion") return "情绪 · " + reviewFineLabelForItem(item);
  if (item.level === 1) return "L1 立即处置";
  if (item.level === 2) return "L2 需关注";
  return reviewItemLevelLabel(item);
}

/** 列表标题随复核状态变化（不要永远写“复核列表”）。 */
function reviewListHeading(status: ReviewFilters["status"]): string {
  if (status === "pending") return "待复核清单";
  if (status === "all") return "全部复核项";
  const found = REVIEW_STATUS_FILTER_OPTIONS.find((option) => option.value === status);
  return (found?.label ?? "复核") + "清单";
}

/** 情绪四维色调：显著 / 接近基准 / 中间状态（只用于弱化/强调，不单独表意）。 */
function emotionDimTone(level: string | null): "high" | "mid" | "normal" {
  const text = String(level ?? "");
  if (text.includes("显著")) return "high";
  if (!text || text.includes("接近")) return "normal";
  return "mid";
}

/**
 * 8502 复核页全屏覆盖层（合同 §5.2，2026-12-21）。
 *
 * 对象：情绪偏离（无关联 clue 或关联 L3 留档线索）+ 风险线索（L1/L2，含合并卡）。
 * 结构：证据（原声/转写/情绪偏离）→ 判断（关联线索/AI 复核批注）→ 结论（人工复核）。
 * 交互：筛选变化即请求；列表点击选中并加载详情；加载更多；ESC/返回关闭。
 * 不改变主屏状态；复核成功后用返回 item 更新详情、重拉列表、显示成功提示并 onChanged。
 */
export function ReviewPanel({ seed, tree, onClose, onChanged }: Props) {
  /* ---------------- 筛选 + 列表 ---------------- */
  const [filters, setFilters] = useState<ReviewFilters>(() => createDefaultReviewFilters());
  const [listVersion, setListVersion] = useState(0);
  const [items, setItems] = useState<ReviewItem[]>([]);
  const [total, setTotal] = useState(0);
  const [listLoading, setListLoading] = useState(true);
  const [listLoadingMore, setListLoadingMore] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const listSeqRef = useRef(0);
  const moreSeqRef = useRef(0);
  const filterRef = useRef(filters);
  filterRef.current = filters;

  /* ---------------- 选中 + 详情 ---------------- */
  const [selected, setSelected] = useState<ReviewSeed | null>(seed);
  const selectedKey = selected ? selected.kind + ":" + selected.id : "";
  const [detail, setDetail] = useState<ReviewDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const detailSeqRef = useRef(0);
  const submitSeqRef = useRef(0);

  /* ---------------- 人工复核表单 ---------------- */
  const [decision, setDecision] = useState<ReviewDecision | null>(null);
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [success, setSuccess] = useState<string | null>(null);

  /* ---------------- 改版：折叠/展开状态 + 下一条 ---------------- */
  const [showGuide, setShowGuide] = useState(true);
  const [showAdvancedFilters, setShowAdvancedFilters] = useState(false);
  const [showMachineDetail, setShowMachineDetail] = useState(false);
  const [showEmotionRaw, setShowEmotionRaw] = useState(false);
  const [showContextMessages, setShowContextMessages] = useState(false);
  const [showImpactDetail, setShowImpactDetail] = useState(false);
  const [showNote, setShowNote] = useState(false);
  const [nextTarget, setNextTarget] = useState<ReviewSeed | null>(null);

  /* ---------------- 音频（单 Audio 实例，真实播放/停止） ---------------- */
  const [playingKey, setPlayingKey] = useState<string | null>(null);
  const [audioError, setAudioError] = useState<{ key: string; text: string } | null>(null);
  const audioHostRef = useRef<HTMLDivElement | null>(null);
  const playerRef = useRef<SingleAudioPlayer<string> | null>(null);
  if (playerRef.current === null) {
    playerRef.current = new SingleAudioPlayer<string>({
      // 必须用 new Audio() 懒创建：单实例；切条自动停上一条；失败显示错误，不假播放。
      createAudio: () => {
        const audio = new Audio();
        try {
          audioHostRef.current?.appendChild(audio);
        } catch {
          /* 保持脱离 DOM 的单实例（不影响播放） */
        }
        return audio as unknown as AudioElementLike;
      },
      resolveError: (url) => describeAudioError(url),
      onChange: (key, failure) => {
        setPlayingKey(key);
        setAudioError(failure ? { key: failure.key, text: failure.text } : null);
      },
    });
  }

  /* ---------------- 关闭：ESC（App 在复核打开时让出 ESC） ---------------- */
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.key !== "Escape") return;
      // 复核页自己消费 ESC：阻止继续冒泡到 App 的 window 监听，避免同时退出聚焦/全屏。
      event.stopPropagation();
      onClose();
    };
    // 捕获阶段监听：入口按钮（线索卡/消息行）为阻止触发行激活会在 keydown 上 stopPropagation，
    // 若只挂冒泡阶段，焦点仍在入口按钮时 ESC 会被截断；捕获阶段保证 ESC 始终由复核页处理。
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [onClose]);

  /* ---------------- 列表：任一筛选变化/版本变化即重拉首屏 ---------------- */
  useEffect(() => {
    let disposed = false;
    const seq = ++listSeqRef.current;
    moreSeqRef.current += 1;
    setListLoading(true);
    setListLoadingMore(false);
    setListError(null);
    setItems([]);
    setTotal(0);
    const current = filterRef.current;
    void (async () => {
      try {
        const raw = await apiGet<unknown>(buildReviewsPath(current, 0));
        if (disposed || seq !== listSeqRef.current) return;
        const data = normalizeReviewList(raw);
        setItems(data.items);
        setTotal(data.total);
      } catch (err) {
        if (disposed || seq !== listSeqRef.current) return;
        setListError(describeApiError(err));
      } finally {
        if (!disposed && seq === listSeqRef.current) setListLoading(false);
      }
    })();
    return () => {
      disposed = true;
    };
  }, [
    filters.status,
    filters.kind,
    filters.tag,
    filters.fromMs,
    filters.toMs,
    filters.areaId,
    filters.cellId,
    filters.inmateId,
    listVersion,
  ]);

  const refreshList = useCallback(() => {
    setListVersion((value) => value + 1);
  }, []);

  /** 加载更多：offset = 已加载条数；筛选已切换时丢弃旧响应。 */
  const loadMore = useCallback(async (): Promise<void> => {
    if (listLoading || listLoadingMore || items.length >= total) return;
    const seq = ++moreSeqRef.current;
    const listGeneration = listSeqRef.current;
    setListLoadingMore(true);
    setListError(null);
    try {
      const raw = await apiGet<unknown>(buildReviewsPath(filters, items.length));
      if (seq !== moreSeqRef.current || listGeneration !== listSeqRef.current) return;
      const data = normalizeReviewList(raw);
      setItems((previous) => mergeReviewItems(previous, data.items));
      setTotal((previous) => Math.max(previous, data.total));
    } catch (err) {
      if (seq !== moreSeqRef.current || listGeneration !== listSeqRef.current) return;
      setListError(describeApiError(err));
    } finally {
      if (seq === moreSeqRef.current) setListLoadingMore(false);
    }
  }, [filters, items.length, listLoading, listLoadingMore, total]);

  const retryList = useCallback((): void => {
    if (items.length === 0) {
      refreshList();
    } else {
      void loadMore();
    }
  }, [items.length, loadMore, refreshList]);

  /* ---------------- 详情：选中变化即加载 ---------------- */
  const loadDetail = useCallback(async (target: ReviewSeed): Promise<void> => {
    const seq = ++detailSeqRef.current;
    // 切换条目：使在途提交的 UI 失效，避免旧提交结果写到新条目上。
    submitSeqRef.current += 1;
    setSubmitting(false);
    setDetailLoading(true);
    setDetailError(null);
    setDetail(null);
    setDecision(null);
    setNote("");
    setSubmitError(null);
    setSuccess(null);
    setShowMachineDetail(false);
    setShowEmotionRaw(false);
    setShowContextMessages(false);
    setShowImpactDetail(false);
    setShowNote(false);
    setNextTarget(null);
    try {
      const raw = await apiGet<unknown>(buildReviewDetailPath(target.kind, target.id));
      if (seq !== detailSeqRef.current) return;
      const parsed = normalizeReviewDetail(raw);
      if (!parsed) {
        setDetailError("复核详情数据异常");
        return;
      }
      setDetail(parsed);
      setDecision(parsed.review.decision);
      setNote(parsed.review.note ?? "");
    } catch (err) {
      if (seq !== detailSeqRef.current) return;
      setDetailError(describeApiError(err));
    } finally {
      if (seq === detailSeqRef.current) setDetailLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!selected) {
      detailSeqRef.current += 1;
      submitSeqRef.current += 1;
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      setSubmitting(false);
      return;
    }
    void loadDetail(selected);
    // 同一 key 重复点击不重拉；切换条目时 selectedKey 变化。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedKey, loadDetail]);

  /* ---------------- 音频：切条目/URL 变化时停上一条；卸载释放 ---------------- */
  const currentAudioUrl = detail?.audio.available ? detail.audio.url : null;
  useEffect(() => {
    playerRef.current?.stop();
  }, [selectedKey, currentAudioUrl]);
  useEffect(() => {
    return () => {
      playerRef.current?.dispose();
    };
  }, []);
  const audioPlaying = currentAudioUrl !== null && playingKey === currentAudioUrl;
  const audioFailed =
    audioError !== null && currentAudioUrl !== null && audioError.key === currentAudioUrl;
  const toggleAudio = useCallback((): void => {
    if (!currentAudioUrl) return;
    void playerRef.current?.toggle(currentAudioUrl, currentAudioUrl);
  }, [currentAudioUrl]);

  /* ---------------- 筛选操作 ---------------- */
  const patchFilters = useCallback((patch: Partial<ReviewFilters>): void => {
    setFilters((previous) => ({ ...previous, ...patch }));
  }, []);

  const handleDateChange = useCallback(
    (which: "from" | "to", value: string): void => {
      if (value === "") {
        patchFilters(which === "from" ? { fromMs: null } : { toMs: null });
        return;
      }
      const parsed = parseReviewDateInput(value, which === "to");
      if (parsed === null) return;
      patchFilters(which === "from" ? { fromMs: parsed } : { toMs: parsed });
    },
    [patchFilters],
  );

  const handleCellChange = useCallback((value: string): void => {
    const cellId = value || null;
    setFilters((previous) => ({
      ...previous,
      cellId,
      // 换监室时清掉不属于新监室的犯人；清空监室（全部）时保留已选犯人。
      inmateId: cellId !== null && cellId !== previous.cellId ? null : previous.inmateId,
    }));
  }, []);

  const resetFilters = useCallback((): void => {
    setFilters(createDefaultReviewFilters());
    // 即使已是默认筛选，重置也强制重拉一次。
    refreshList();
  }, [refreshList]);

  const cellOptions = useMemo(() => reviewCellOptions(tree), [tree]);
  const inmateOptions = useMemo(
    () => reviewInmateOptions(tree, filters.cellId),
    [tree, filters.cellId],
  );
  const rangeInvalid =
    filters.fromMs !== null && filters.toMs !== null && filters.fromMs > filters.toMs;

  /* ---------------- 提交复核 ---------------- */
  const submitReview = useCallback(async (): Promise<void> => {
    if (!detail || !decision || submitting) return;
    const target = { kind: detail.kind, id: detail.id };
    const submittedDecision = decision;
    const seq = ++submitSeqRef.current;
    const detailGeneration = detailSeqRef.current;
    setSubmitting(true);
    setSubmitError(null);
    setSuccess(null);
    // “下一条待复核”：仅待复核列表下提供；取当前列表里紧邻的下一条（提交后列表会刷新）。
    const currentIndex = items.findIndex(
      (item) => item.kind === detail.kind && item.id === detail.id,
    );
    const afterCurrent =
      currentIndex >= 0
        ? [...items.slice(currentIndex + 1), ...items.slice(0, currentIndex)]
        : items;
    const nextItem =
      filters.status === "pending"
        ? afterCurrent.find((item) => !(item.kind === detail.kind && item.id === detail.id))
        : undefined;
    const nextSeed: ReviewSeed | null = nextItem
      ? { kind: nextItem.kind, id: nextItem.id }
      : null;
    setNextTarget(null);
    try {
      const raw = await apiPost<unknown>(
        buildReviewSubmitPath(target.kind, target.id),
        buildReviewSubmitBody(submittedDecision, note),
      );
      const stillCurrent =
        seq === submitSeqRef.current && detailGeneration === detailSeqRef.current;
      const record = typeof raw === "object" && raw !== null ? (raw as Record<string, unknown>) : null;
      const rawItem = record && "item" in record ? record.item : raw;
      let next = normalizeReviewDetail(rawItem);
      if (!next && stillCurrent) {
        // 兼容后端未按合同返回 item：重新 GET 一次详情。
        try {
          const fresh = await apiGet<unknown>(buildReviewDetailPath(target.kind, target.id));
          next = normalizeReviewDetail(fresh);
        } catch {
          next = null;
        }
      }
      if (seq !== submitSeqRef.current || detailGeneration !== detailSeqRef.current) {
        // 用户已切走：不覆盖当前条目，但服务端已变更，仍需刷新主屏与列表。
        onChanged?.();
        refreshList();
        return;
      }
      if (next) {
        setDetail(next);
        setDecision(next.review.decision ?? submittedDecision);
        setNote(next.review.note ?? "");
        setSuccess(reviewSubmitSuccessText(submittedDecision));
        setNextTarget(nextSeed);
      } else {
        setSubmitError("提交成功，但返回的复核详情异常，请重新选择该条目确认结果");
      }
      onChanged?.();
      refreshList();
    } catch (err) {
      if (seq === submitSeqRef.current && detailGeneration === detailSeqRef.current) {
        setSubmitError(describeApiError(err));
      }
    } finally {
      if (seq === submitSeqRef.current) setSubmitting(false);
    }
  }, [detail, decision, note, submitting, onChanged, refreshList, items, filters.status]);

  /* ---------------- 派生展示值 ---------------- */
  const emotionDims = useMemo(
    () => (detail?.emotion ? reviewEmotionDimRows(detail.emotion) : []),
    [detail?.emotion],
  );
  const clueRiskViews = useMemo(
    () => (detail?.clue ? reviewClueRiskViews(detail.clue) : []),
    [detail?.clue],
  );
  const detailKind = detail?.kind ?? selected?.kind ?? null;
  const detailId = detail?.id ?? selected?.id ?? "";

  /* ---------------- 改版：派生展示值 + 下一条 ---------------- */
  const advancedActiveCount =
    (filters.tag !== "all" ? 1 : 0) +
    (filters.fromMs !== null || filters.toMs !== null ? 1 : 0) +
    (filters.cellId !== null ? 1 : 0) +
    (filters.inmateId !== null ? 1 : 0);

  const heroTone: "l1" | "l2" | "emotion" | "neutral" = !detail
    ? "neutral"
    : detail.kind === "emotion"
      ? "emotion"
      : (detail.clue?.level ?? detail.level) === 1
        ? "l1"
        : (detail.clue?.level ?? detail.level) === 2
          ? "l2"
          : "neutral";

  const heroTag = !detail
    ? ""
    : detail.kind === "emotion"
      ? "仅辅助证据"
      : (detail.clue?.level ?? detail.level) === 1
        ? "立即处置"
        : (detail.clue?.level ?? detail.level) === 2
          ? "需关注"
          : "仅留档";

  const heroReason = !detail
    ? ""
    : detail.kind === "clue"
      ? detail.clue?.reason_standard?.trim() || detail.clue?.chair_summary?.trim() || "—"
      : "仅辅助证据，不单独判级；不作为处置依据";

  const heroAdvice = !detail
    ? ""
    : detail.kind === "clue"
      ? "先听原声；确认风险属实点「确认（维持）」，不属实点「误报」，拿不准点「待复查」。"
      : "先听原声；情绪波动值得关注点「确认（维持）」，不属实点「误报」，拿不准点「待复查」。";

  const transcriptParts = useMemo(() => {
    if (!detail) return null;
    const text = detail.transcript || "";
    const quote = (detail.clue?.evidence_quote ?? "").trim();
    if (!quote || !text.includes(quote)) return null;
    const index = text.indexOf(quote);
    return {
      before: text.slice(0, index),
      match: quote,
      after: text.slice(index + quote.length),
    };
  }, [detail]);

  const emotionGauge = useMemo(() => {
    const emo = detail?.emotion;
    if (!emo || emo.deviation === null || !Number.isFinite(emo.deviation)) return null;
    const deviation = emo.deviation;
    const warn = emo.thresholds?.warn ?? 5;
    const alarm = emo.thresholds?.alarm ?? 7;
    const max = Math.max(alarm * 2, deviation * 1.15, 1);
    return {
      pct: Math.min(100, Math.max(0, (deviation / max) * 100)),
      tone: deviation >= alarm ? "alarm" : deviation >= warn ? "warn" : "normal",
      normalPct: (warn / max) * 100,
      lightPct: ((alarm - warn) / max) * 100,
      alarmPct: ((max - alarm) / max) * 100,
    };
  }, [detail?.emotion]);

  const machineSummary = useMemo(() => reviewMachineSummary(detail?.ai), [detail?.ai]);
  const activePushStatus = detail ? detail.push?.status ?? detail.clue?.push_status ?? null : null;
  const linkedClue = !!(detail && detail.kind === "emotion" && detail.clue);

  const goNext = useCallback((): void => {
    if (!nextTarget) return;
    setDetail(null);
    setDecision(null);
    setNote("");
    setSubmitError(null);
    setSuccess(null);
    setNextTarget(null);
    setSelected({ kind: nextTarget.kind, id: nextTarget.id });
  }, [nextTarget]);

  return (
    <div className="v2-review" role="dialog" aria-label="复核">
      {/* 单 Audio 实例挂载点（隐藏；首次点「播放原声」才 new Audio，切条复用同一实例）。 */}
      <div ref={audioHostRef} hidden className="v2-audio-host" aria-hidden="true" />

      <header className="v2-review-head">
        <button
          type="button"
          className="v2-review-back"
          data-testid="review-close"
          onClick={onClose}
          title="返回大屏（ESC）"
        >
          ← 返回大屏
        </button>
        <div className="v2-review-title-group">
          <h2>复核</h2>
          <span className="v2-review-sub">值班民警 · 证据 → 判断 → 结论</span>
        </div>
        <span className="v2-review-head-meta">
          {filters.status === "pending" ? "待复核 " : "筛选结果 "}
          {total} 条
        </span>
      </header>

      {showGuide ? (
        <section className="v2-review-guide" id="review-guide" aria-label="页面说明" data-testid="review-guide">
          <div className="v2-review-guide-item">
            <span className="v2-review-guide-k">这是什么</span>
            <span className="v2-review-guide-v">
              值班复核台：系统筛出线索（L1 立即处置 / L2 需关注）与情绪偏离，由人复核；L3 仅留档
            </span>
          </div>
          <div className="v2-review-guide-item">
            <span className="v2-review-guide-k">有什么用</span>
            <span className="v2-review-guide-v">
              确认=认可系统判断（保留）· 误报=关闭/不计入统计 · 待复查=稍后再看（进入「待复查」）；影响等级/推送/统计并留痕
            </span>
          </div>
          <div className="v2-review-guide-item v2-review-guide-item--how">
            <span className="v2-review-guide-k">怎么用</span>
            <span className="v2-review-guide-v">
              <b className="v2-review-guide-num">1</b> 听原声
              <i aria-hidden="true">→</i>
              <b className="v2-review-guide-num">2</b> 看证据
              <i aria-hidden="true">→</i>
              <b className="v2-review-guide-num">3</b> 选结论并提交
            </span>
          </div>
          <button
            type="button"
            className="v2-review-guide-toggle"
            data-testid="review-guide-toggle"
            aria-expanded={true}
            aria-controls="review-guide"
            onClick={() => setShowGuide(false)}
            title="收起页面说明"
          >
            收起
          </button>
        </section>
      ) : (
        <button
          type="button"
          className="v2-review-guide-open"
          data-testid="review-guide-open"
          aria-expanded={false}
          aria-controls="review-guide"
          onClick={() => setShowGuide(true)}
        >
          ⓘ 查看页面说明（是什么 / 有什么用 / 怎么用）
        </button>
      )}

      {/* 筛选：主筛选（状态/类型）+ 更多筛选（标签/时间/监室/犯人）；任一变化即重新请求 */}
      <div className="v2-review-filters" data-testid="review-filters">
        <div className="v2-review-status-tabs" role="group" aria-label="复核状态筛选">
          {REVIEW_STATUS_FILTER_OPTIONS.map((option) => {
            const active = filters.status === option.value;
            return (
              <button
                key={option.value}
                type="button"
                className={"v2-review-tab" + (active ? " is-on" : "")}
                aria-pressed={active}
                data-testid="review-filter-status"
                data-status={option.value}
                onClick={() => patchFilters({ status: option.value })}
              >
                {option.label}
              </button>
            );
          })}
        </div>
        <div className="v2-review-filter-row" role="group" aria-label="类型筛选">
          <span className="v2-review-filter-label">类型</span>
          {REVIEW_KIND_FILTER_OPTIONS.map((option) => {
            const active = filters.kind === option.value;
            return (
              <button
                key={option.value}
                type="button"
                className={"v2-review-seg" + (active ? " is-on" : "")}
                aria-pressed={active}
                data-testid="review-filter-kind"
                data-kind={option.value}
                onClick={() => patchFilters({ kind: option.value })}
              >
                {option.label}
              </button>
            );
          })}
        </div>
        <button
          type="button"
          className={
            "v2-review-adv-toggle" +
            (showAdvancedFilters ? " is-open" : "") +
            (advancedActiveCount > 0 ? " has-active" : "")
          }
          aria-expanded={showAdvancedFilters}
          data-testid="review-more-filters"
          onClick={() => setShowAdvancedFilters((value) => !value)}
        >
          更多筛选
          {advancedActiveCount > 0 ? <b>{advancedActiveCount}</b> : null}
          <i aria-hidden="true">{showAdvancedFilters ? "▴" : "▾"}</i>
        </button>
        <button
          type="button"
          className="v2-btn v2-review-reset"
          data-testid="review-reset"
          onClick={resetFilters}
        >
          重置
        </button>

        {showAdvancedFilters ? (
          <div className="v2-review-advanced" data-testid="review-advanced-filters">
            <div className="v2-review-filter-row" role="group" aria-label="标签筛选">
              <span className="v2-review-filter-label">标签</span>
              {REVIEW_TAG_FILTER_OPTIONS.map((option) => {
                const active = filters.tag === option.value;
                return (
                  <button
                    key={option.value}
                    type="button"
                    className={"v2-fchip" + (active ? " is-on" : "")}
                    aria-pressed={active}
                    data-testid="review-filter-tag"
                    data-tag={option.value}
                    onClick={() => patchFilters({ tag: option.value })}
                  >
                    {option.label}
                  </button>
                );
              })}
            </div>
            <div className="v2-review-filter-row v2-review-filter-row--fields">
              <span className="v2-review-filter-label">时间</span>
              <input
                type="date"
                className="v2-review-date"
                data-testid="review-filter-from"
                aria-label="开始日期"
                value={reviewDateInputValue(filters.fromMs)}
                onChange={(event) => handleDateChange("from", event.target.value)}
              />
              <span className="v2-review-range-sep">至</span>
              <input
                type="date"
                className="v2-review-date"
                data-testid="review-filter-to"
                aria-label="结束日期"
                value={reviewDateInputValue(filters.toMs)}
                onChange={(event) => handleDateChange("to", event.target.value)}
              />
              {rangeInvalid ? (
                <span className="v2-review-range-warn" data-testid="review-range-warn">
                  开始日期晚于结束日期
                </span>
              ) : null}
              <label className="v2-review-select-field">
                <span>监室</span>
                <select
                  data-testid="review-filter-cell"
                  value={filters.cellId ?? ""}
                  onChange={(event) => handleCellChange(event.target.value)}
                >
                  <option value="">全部监室</option>
                  {cellOptions.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
              <label className="v2-review-select-field">
                <span>犯人</span>
                <select
                  data-testid="review-filter-inmate"
                  value={filters.inmateId ?? ""}
                  onChange={(event) => patchFilters({ inmateId: event.target.value || null })}
                >
                  <option value="">全部犯人</option>
                  {inmateOptions.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>
          </div>
        ) : null}
      </div>

      <div className="v2-review-body">
        {/* 左列表 */}
        <aside className="v2-review-list-panel">
          <div className="v2-review-list" data-testid="review-list">
            <div className="v2-review-list-head">
              <b>{reviewListHeading(filters.status)}</b>
              <span className="v2-review-mut" title="按时间倒序：最新在前">
                共 {total} 条{items.length > 0 ? " · 已加载 " + items.length : ""}
              </span>
            </div>
            {listError ? (
              <div className="v2-review-error" role="alert" data-testid="review-list-error">
                <span>列表加载失败：{listError}</span>
                <button type="button" className="v2-btn" onClick={retryList}>
                  重试
                </button>
              </div>
            ) : null}
            {listLoading ? (
              <div className="v2-review-loading" data-testid="review-list-loading">
                加载中…
              </div>
            ) : null}
            {!listLoading && !listError && items.length === 0 ? (
              <div className="v2-review-empty" data-testid="review-list-empty">
                <b>当前没有{filters.status === "pending" ? "待复核" : "符合条件的"}记录</b>
                <span>可以切换到「已确认」「误报」「待复查」或「全部」看看。</span>
                <button type="button" className="v2-btn" onClick={resetFilters}>
                  查看全部待复核
                </button>
              </div>
            ) : null}
            {items.map((item) => {
              const key = reviewItemKey(item.kind, item.id);
              const active = selectedKey === key;
              const itemTone =
                item.kind === "emotion"
                  ? "emotion"
                  : item.level === 1
                    ? "l1"
                    : item.level === 2
                      ? "l2"
                      : "neutral";
              return (
                <button
                  key={key}
                  type="button"
                  className={"v2-review-item v2-review-item--" + itemTone + (active ? " is-selected" : "")}
                  data-testid="review-item"
                  data-kind={item.kind}
                  data-id={item.id}
                  data-status={item.status}
                  aria-pressed={active}
                  title={reviewKindLabel(item.kind) + " · " + (item.text || item.id)}
                  onClick={() => {
                    // 切换条目先清掉旧详情，避免新选中项短暂显示上一条内容；重复点同一条不重拉。
                    if (!active) {
                      setDetail(null);
                      setDecision(null);
                      setNote("");
                      setSubmitError(null);
                      setSuccess(null);
                      setSelected({ kind: item.kind, id: item.id });
                    }
                  }}
                >
                  <span className="v2-review-item-rail" aria-hidden="true" />
                  <span className="v2-review-item-main">
                    <span className="v2-review-item-top">
                      <span
                        className={"v2-review-item-badge v2-review-item-badge--" + itemTone}
                        title={
                          itemTone === "l1"
                            ? "L1 立即处置"
                            : itemTone === "l2"
                              ? "L2 需关注"
                              : itemTone === "emotion"
                                ? "情绪标签：仅辅助证据，不单独判级"
                                : "L3 仅留档，不进入待复核队列"
                        }
                      >
                        {reviewItemBadgeText(item)}
                      </span>
                      {item.kind === "clue" && item.risk_label ? (
                        <span className="v2-review-item-risk">{item.risk_label}</span>
                      ) : null}
                      {item.kind === "emotion" && item.clue_id ? (
                        <span className="v2-review-link-tag" title="关联 L3 留档线索">
                          关联 L3
                        </span>
                      ) : null}
                      <span className="v2-review-time" title={formatReviewDateTime(item.ts)}>
                        {formatReviewClock(item.ts)}
                      </span>
                    </span>
                    <span className="v2-review-item-text">{reviewItemText(item)}</span>
                    <span className="v2-review-item-bottom">
                      <span className="v2-review-item-who">{reviewItemWho(item)}</span>
                      <span className={"v2-review-status v2-review-status--" + item.status}>
                        {reviewItemStatusLabel(item)}
                      </span>
                    </span>
                  </span>
                </button>
              );
            })}
          </div>
          {items.length < total ? (
            <button
              type="button"
              className="v2-review-more"
              data-testid="review-more"
              disabled={listLoadingMore}
              onClick={() => {
                void loadMore();
              }}
            >
              {listLoadingMore
                ? "加载中…"
                : "加载更多（剩余 " + (total - items.length) + " 条）"}
            </button>
          ) : null}
        </aside>

        {/* 右详情 */}
        <section className="v2-review-detail-panel">
          {!selected ? (
            <div className="v2-review-placeholder" data-testid="review-empty-detail">
              <span className="v2-review-placeholder-kicker">值班复核台</span>
              <b>从左侧选一条开始复核</b>
              <span className="v2-review-placeholder-desc">
                系统先筛，人来定夺。你的结论会决定线索等级、推送与统计，并全程留痕。
              </span>
              <ol className="v2-review-empty-steps" aria-label="复核步骤">
                <li>
                  <i>1</i>
                  <b>听原声</b>
                  <span>播放原始音频，避免只看文字误判</span>
                </li>
                <li>
                  <i>2</i>
                  <b>看证据</b>
                  <span>对照转写、情绪标签与机器意见</span>
                </li>
                <li>
                  <i>3</i>
                  <b>选结论</b>
                  <span>确认 / 误报 / 待复查，并提交留痕</span>
                </li>
              </ol>
              <div className="v2-review-legend" aria-label="颜色图例">
                <span><i className="v2-review-dot v2-review-dot--l1" />L1 立即处置</span>
                <span><i className="v2-review-dot v2-review-dot--l2" />L2 需关注</span>
                <span><i className="v2-review-dot v2-review-dot--emotion" />情绪标签（仅辅助证据）</span>
                <span><i className="v2-review-dot v2-review-dot--gray" />L3 仅留档，不进入待复核队列</span>
              </div>
            </div>
          ) : (
            <div
              className={"v2-review-detail v2-review-detail--" + heroTone}
              data-testid="review-detail"
              data-kind={detailKind ?? ""}
              data-id={detailId}
            >
              {detailLoading ? (
                <div className="v2-review-loading" data-testid="review-detail-loading">
                  正在加载复核详情…
                </div>
              ) : null}
              {detailError ? (
                <div className="v2-review-error" role="alert" data-testid="review-detail-error">
                  <span>详情加载失败：{detailError}</span>
                  <button
                    type="button"
                    className="v2-btn"
                    onClick={() => {
                      if (selected) void loadDetail(selected);
                    }}
                  >
                    重试
                  </button>
                </div>
              ) : null}
              {detail ? (
                <>
                  {/* 一句话结论条：对象 + 一句原因 + 建议动作 + 元信息 */}
                  <div className={"v2-review-detail-head v2-review-hero v2-review-hero--" + heroTone}>
                    <div className="v2-review-detail-title-row">
                      <h3 data-testid="review-detail-title">{reviewDetailTitle(detail)}</h3>
                      <span
                        className={"v2-review-hero-tag v2-review-hero-tag--" + heroTone}
                        title={
                          heroTone === "l1"
                            ? "L1 立即处置"
                            : heroTone === "l2"
                              ? "L2 需关注"
                              : heroTone === "emotion"
                                ? "情绪标签：仅辅助证据，不单独判级"
                                : "L3 仅留档，不进入待复核队列"
                        }
                      >
                        {heroTag}
                      </span>
                      <span
                        className={"v2-review-status v2-review-status--" + detail.review.status}
                        data-testid="review-status-badge"
                        data-status={detail.review.status}
                      >
                        {detail.review.status_label}
                      </span>
                    </div>
                    <div className="v2-review-hero-reason">
                      <span className="v2-review-hero-k">系统判断</span>
                      <span className="v2-review-hero-reason-text">{heroReason}</span>
                    </div>
                    <div className="v2-review-hero-advice">
                      <span className="v2-review-hero-k">下一步</span>
                      <span>{heroAdvice}</span>
                    </div>
                    <div className="v2-review-detail-meta">
                      <span>{formatReviewDateTime(detail.ts)}</span>
                      <span>{reviewDetailWho(detail)}</span>
                      {detail.node_id ? <span>床位 {detail.node_id}</span> : null}
                      <span>{detail.kind === "clue" ? detail.id : "消息 #" + detail.id}</span>
                    </div>
                  </div>

                  <ol className="v2-review-steps" data-testid="review-steps" aria-label="复核步骤">
                    <li>
                      <i>1</i>
                      <span>证据</span>
                    </li>
                    <li>
                      <i>2</i>
                      <span>判断</span>
                    </li>
                    <li>
                      <i>3</i>
                      <span>结论</span>
                    </li>
                  </ol>

                  {/* 1 证据 */}
                  <div className="v2-review-columns">
                  <section className="v2-review-section" data-section="evidence">
                    <div className="v2-review-section-head">
                      <span className="v2-review-step-no">1</span>
                      <h4>证据</h4>
                      <span className="v2-review-mut">先听原声，再对照文字与情绪偏离</span>
                    </div>
                    <div className="v2-review-evidence-top">
                      <div className="v2-review-audio-card">
                        <div className="v2-review-block-head">
                          <h5>原声</h5>
                          <span className="v2-review-mut">保留 7 天</span>
                        </div>
                        <button
                          type="button"
                          className={"v2-review-audio" + (audioPlaying ? " is-playing" : "")}
                          data-testid="review-audio"
                          data-audio-url={detail.audio.url ?? ""}
                          data-audio-available={detail.audio.available ? "1" : "0"}
                          aria-pressed={audioPlaying}
                          disabled={!detail.audio.available || !detail.audio.url}
                          title={
                            !detail.audio.available
                              ? "该条目没有可用音频片段"
                              : audioPlaying
                                ? "停止播放"
                                : "播放原声"
                          }
                          onClick={toggleAudio}
                        >
                          {audioPlaying
                            ? "■ 停止播放"
                            : detail.audio.available
                              ? "▶ 播放原声"
                              : "无音频"}
                        </button>
                        <span className="v2-review-mut v2-review-audio-meta">
                          {detail.audio.available
                            ? detail.audio.duration_ms !== null && detail.audio.duration_ms > 0
                              ? "原声时长 " + formatReviewNumber(detail.audio.duration_ms / 1000, 1) + " 秒"
                              : "原声片段"
                            : "该条目没有可用音频片段"}
                        </span>
                        {audioFailed ? (
                          <span
                            className="v2-review-audio-err"
                            role="alert"
                            data-testid="review-audio-error"
                            data-audio-error="1"
                          >
                            播放失败：{audioError?.text}
                          </span>
                        ) : null}
                        <span className="v2-review-audio-hint">先听后看：以原声为准，文字与机器意见仅作辅助。</span>
                      </div>

                      <div className="v2-review-transcript-card" data-testid="review-transcript">
                        <div className="v2-review-block-head">
                          <h5>转写原文</h5>
                          <span className="v2-review-mut">
                            {detail.kind === "clue" ? "线索原文/摘要" : "该条消息转写"}
                          </span>
                        </div>
                        <p className="v2-review-quote">
                          {transcriptParts ? (
                            <>
                              {transcriptParts.before}
                              <mark className="v2-review-mark" title="系统引用的原文">
                                {transcriptParts.match}
                              </mark>
                              {transcriptParts.after}
                            </>
                          ) : (
                            detail.transcript || "—"
                          )}
                        </p>
                        {detail.kind === "clue" && detail.messages.length > 0 ? (
                          <div className="v2-review-messages" data-testid="review-messages">
                            {detail.messages.length > 2 ? (
                              <button
                                type="button"
                                className="v2-review-linkbtn v2-review-context-toggle"
                                data-testid="review-context-toggle"
                                aria-expanded={showContextMessages}
                                onClick={() => setShowContextMessages((value) => !value)}
                              >
                                {showContextMessages
                                  ? "收起上下文消息（" + detail.messages.length + " 条）"
                                  : "展开上下文消息（" + detail.messages.length + " 条）"}
                              </button>
                            ) : (
                              <div className="v2-review-subhead">相关消息（{detail.messages.length} 条）</div>
                            )}
                            {detail.messages.length <= 2 || showContextMessages
                              ? detail.messages.map((message) => (
                                  <div
                                    key={message.message_id}
                                    className="v2-review-msg"
                                    data-testid="review-message"
                                    data-message-id={message.message_id}
                                  >
                                    <span className="v2-review-msg-time">
                                      {formatReviewDateTime(message.ts).slice(11)}
                                    </span>
                                    <span className="v2-review-msg-text">{message.text || "—"}</span>
                                    {message.level ? (
                                      <span className={"v2-review-lv v2-review-lv--" + message.level}>
                                        L{message.level}
                                      </span>
                                    ) : null}
                                    {message.emotion ? (
                                      <span className="v2-review-emo">
                                        {message.emotion}
                                        {message.emotion_score !== null
                                          ? " " + formatReviewNumber(message.emotion_score)
                                          : ""}
                                      </span>
                                    ) : null}
                                  </div>
                                ))
                              : null}
                          </div>
                        ) : null}
                      </div>
                    </div>

                    <div className="v2-review-block v2-review-emotion-card" data-testid="review-emotion">
                      <div className="v2-review-block-head">
                        <h5>情绪标签</h5>
                        <span className="v2-review-mut">仅辅助证据，不单独判级</span>
                      </div>
                      <div className="v2-review-fine-emotion">
                        <span data-testid="review-emotion-label">
                          <FineEmotionTag label={reviewFineLabelForDetail(detail)} size="md" />
                        </span>
                      </div>
                      {detail.emotion ? null : (
                        <div className="v2-review-empty-inline" data-testid="review-emotion-empty">
                          无声学偏离记录：当前标签按文本 / 可用证据给出，仅作辅助。
                        </div>
                      )}
                    </div>
                  </section>

                  {/* 2 判断 */}
                  <section className="v2-review-section" data-section="judgment">
                    <div className="v2-review-section-head">
                      <span className="v2-review-step-no">2</span>
                      <h4>判断</h4>
                      <span className="v2-review-mut">系统为什么标它，以及机器意见（仅供参考）</span>
                    </div>

                    <div
                      className={"v2-review-block v2-review-clue-card" + (detail.clue ? "" : " is-empty")}
                      data-testid="review-clue"
                      data-has-clue={detail.clue ? "1" : "0"}
                      data-clue-id={detail.clue?.clue_id ?? ""}
                      data-level={detail.clue?.level ?? ""}
                    >
                      <div className="v2-review-block-head">
                        <h5>{detail.kind === "clue" ? "风险线索" : "关联线索"}</h5>
                        {detail.clue && detail.kind === "emotion" ? (
                          <span className="v2-review-link-tag">关联 L{detail.clue.level ?? "—"} 留档</span>
                        ) : null}
                        {detail.clue && detail.kind === "emotion" ? (
                          <span className="v2-review-link-tag">不进入待复核队列</span>
                        ) : null}
                        {detail.clue && detail.kind === "clue" ? (
                          <span
                            className={
                              "v2-review-status v2-review-status--" + detail.clue.review_status
                            }
                          >
                            {detail.clue.review_status_label}
                          </span>
                        ) : null}
                      </div>
                      {detail.clue ? (
                        <>
                          <div className="v2-review-clue-top">
                            <span
                              className={"v2-review-lv v2-review-lv--" + (detail.clue.level ?? "none")}
                            >
                              L{detail.clue.level ?? "—"}
                            </span>
                            <span className="v2-review-risk-chips">
                              {clueRiskViews.length > 0 ? (
                                clueRiskViews.map((view) => (
                                  <span
                                    key={view.dir}
                                    className={"v2-review-risk" + (view.primary ? " is-primary" : "")}
                                    title={
                                      (view.primary ? "主风险方向：" : "次要风险方向：") +
                                      view.label +
                                      (view.known ? "" : "（未知方向，按危险降级展示）")
                                    }
                                  >
                                    {view.label}
                                    {view.primary ? "" : "（次）"}
                                  </span>
                                ))
                              ) : (
                                <span className="v2-review-risk">{reviewClueRiskTitle(detail.clue)}</span>
                              )}
                            </span>
                            {detail.kind === "clue" ? (
                              <span className="v2-review-mut">
                                线索状态：{reviewGradeStatusLabel(detail.clue.grade_status)}
                              </span>
                            ) : null}
                            <span className="v2-review-mut">
                              推送：{reviewPushStatusLabel(detail.push?.status ?? detail.clue.push_status)}
                            </span>
                          </div>
                          <div className="v2-review-clue-facts">
                            <div className="v2-review-field">
                              <span className="v2-review-k">标准理由</span>
                              {detail.clue.reason_standard ? (
                                <p>{detail.clue.reason_standard}</p>
                              ) : (
                                <p className="v2-review-mut">未提供标准理由</p>
                              )}
                            </div>
                            {detail.clue.evidence_quote ? (
                              <div className="v2-review-field">
                                <span className="v2-review-k">原文引用</span>
                                <p className="v2-review-quote v2-review-quote--inline">
                                  「{detail.clue.evidence_quote}」
                                </p>
                              </div>
                            ) : null}
                            {detail.clue.chair_summary &&
                            detail.clue.chair_summary !== detail.transcript ? (
                              <div className="v2-review-field">
                                <span className="v2-review-k">线索摘要</span>
                                <p>{detail.clue.chair_summary}</p>
                              </div>
                            ) : null}
                          </div>
                          {detail.kind === "emotion" ? (
                            <div className="v2-review-clue-note">
                              关联 L3 线索仅留档、不进入待复核队列；情绪偏离复核会同步更新该线索状态（误报时消息移出统计）。
                            </div>
                          ) : null}
                        </>
                      ) : (
                        <div className="v2-review-noclue" data-testid="review-no-clue">
                          {REVIEW_NO_CLUE_TEXT}
                        </div>
                      )}
                    </div>

                    <div className="v2-review-block v2-review-machine" data-testid="review-ai">
                      <div className="v2-review-block-head">
                        <h5>机器意见</h5>
                        <span className="v2-review-mut">
                          7B 主判 · 4B 复核 · 批注；仅供参考，最终由你判断
                        </span>
                      </div>
                      {reviewAiHasContent(detail.ai) && reviewAiAvailable(detail.ai) ? (
                        <>
                          <div className={"v2-review-machine-summary v2-review-machine-summary--" + machineSummary.tone}>
                            <div className="v2-review-machine-pills">
                              {machineSummary.pills.map((pill) => (
                                <span
                                  key={pill.key}
                                  className={"v2-review-mp v2-review-mp--" + pill.tone}
                                  data-ai-pill={pill.key}
                                >
                                  <b>{pill.label}</b>
                                  <span>{pill.value}</span>
                                </span>
                              ))}
                            </div>
                            <span className="v2-review-machine-note">{machineSummary.text}</span>
                            <button
                              type="button"
                              className="v2-review-linkbtn v2-review-machine-toggle"
                              aria-expanded={showMachineDetail}
                              data-testid="review-ai-toggle"
                              onClick={() => setShowMachineDetail((value) => !value)}
                            >
                              {showMachineDetail ? "收起机器理由" : "展开机器理由"}
                            </button>
                          </div>
                          {showMachineDetail ? (
                            <div className="v2-review-ai-grid">
                              <div className="v2-review-ai-block" data-testid="review-ai-semantic">
                                <div className="v2-review-ai-head">
                                  <b>7B 主判</b>
                                  {detail.ai?.semantic ? (
                                    <span
                                      className={
                                        "v2-review-ai-label" +
                                        (detail.ai.semantic.label_zh === "不确定" ? " is-muted" : "")
                                      }
                                    >
                                      {detail.ai.semantic.label_zh}
                                    </span>
                                  ) : null}
                                </div>
                                {detail.ai?.semantic ? (
                                  <>
                                    <div className="v2-review-ai-meta">
                                      {detail.ai.semantic.model
                                        ? "模型：" + detail.ai.semantic.model + " · "
                                        : ""}
                                      置信 {formatReviewConfidence(detail.ai.semantic.confidence)}
                                    </div>
                                    {detail.ai.semantic.reason ? (
                                      <p>{detail.ai.semantic.reason}</p>
                                    ) : null}
                                    {detail.ai.semantic.evidence_quotes.length > 0 ? (
                                      <div className="v2-review-ai-quotes">
                                        {detail.ai.semantic.evidence_quotes.map((quote, index) => (
                                          <span
                                            key={quote + "-" + index}
                                            className="v2-review-quote v2-review-quote--inline"
                                          >
                                            「{quote}」
                                          </span>
                                        ))}
                                      </div>
                                    ) : null}
                                  </>
                                ) : (
                                  <div className="v2-review-mut">无 7B 主判</div>
                                )}
                              </div>
                              <div className="v2-review-ai-block" data-testid="review-ai-committee">
                                <div className="v2-review-ai-head">
                                  <b>4B 复核</b>
                                  {detail.ai?.committee ? (
                                    <span className="v2-review-ai-label">
                                      {detail.ai.committee.label_zh}
                                      {detail.ai.committee.disagreement
                                        ? " · 与 7B 原始判断有分歧"
                                        : ""}
                                    </span>
                                  ) : null}
                                </div>
                                {detail.ai?.committee ? (
                                  <>
                                    <div className="v2-review-ai-meta">
                                      {[
                                        detail.ai.committee.model
                                          ? "模型：" + detail.ai.committee.model
                                          : null,
                                        detail.ai.committee.risk_dir
                                          ? "方向：" + detail.ai.committee.risk_dir
                                          : null,
                                      ]
                                        .filter(Boolean)
                                        .join(" · ") || "—"}
                                    </div>
                                    {detail.ai.committee.reason ? (
                                      <p>{detail.ai.committee.reason}</p>
                                    ) : null}
                                  </>
                                ) : (
                                  <div className="v2-review-mut">无 4B 复核</div>
                                )}
                              </div>
                              <div className="v2-review-ai-block" data-testid="review-ai-annotation">
                                <div className="v2-review-ai-head">
                                  <b>AI 批注</b>
                                  {detail.ai?.annotation ? (
                                    <span
                                      className={
                                        "v2-review-ai-label" +
                                        (detail.ai.annotation.valid === false ? " is-warn" : "")
                                      }
                                    >
                                      {detail.ai.annotation.status_label}
                                      {detail.ai.annotation.valid === false
                                        ? " · 引用校验未通过"
                                        : detail.ai.annotation.valid === true
                                          ? " · 引用有效"
                                          : ""}
                                    </span>
                                  ) : null}
                                </div>
                                {detail.ai?.annotation ? (
                                  <>
                                    <div className="v2-review-ai-meta">
                                      {[
                                        detail.ai.annotation.model
                                          ? "模型：" + detail.ai.annotation.model
                                          : null,
                                        detail.ai.annotation.level_hint
                                          ? "等级建议：" +
                                            reviewAiLevelHintLabel(detail.ai.annotation.level_hint)
                                          : null,
                                      ]
                                        .filter(Boolean)
                                        .join(" · ") || "—"}
                                    </div>
                                    {detail.ai.annotation.reason ? (
                                      <p>{detail.ai.annotation.reason}</p>
                                    ) : null}
                                    {detail.ai.annotation.plan ? (
                                      <p>
                                        <span className="v2-review-k">计划</span>
                                        {detail.ai.annotation.plan}
                                      </p>
                                    ) : null}
                                    {detail.ai.annotation.measures.length > 0 ? (
                                      <div className="v2-review-measures">
                                        <span className="v2-review-k">处置建议</span>
                                        {detail.ai.annotation.measures.map((item, index) => (
                                          <span key={item + "-" + index} className="v2-review-chip">
                                            {item}
                                          </span>
                                        ))}
                                      </div>
                                    ) : null}
                                  </>
                                ) : (
                                  <div className="v2-review-mut">无批注</div>
                                )}
                              </div>
                            </div>
                          ) : null}
                        </>
                      ) : (
                        <>
                          <div className="v2-review-noai" data-testid="review-no-ai">
                            {REVIEW_NO_AI_TEXT}
                          </div>
                          {detail.ai?.annotation?.status === "failed" ? (
                            <div className="v2-review-mut" data-testid="review-ai-failed-note">
                              机器批注未生成可用结论（失败），本次不展示；不伪造 AI 复核。
                            </div>
                          ) : null}
                        </>
                      )}
                    </div>
                  </section>

                  </div>

                  {/* 3 结论（吸底） */}
                  <section className="v2-review-section v2-review-conclusion" data-section="conclusion">
                    <div className="v2-review-section-head">
                      <span className="v2-review-step-no">3</span>
                      <h4>结论</h4>
                      <span className="v2-review-mut">由你决定 · 可重复提交</span>
                      <span className="v2-review-scroll-hint" title="页面下方还有内容，可滚动查看">
                        ↕ 滚动看全
                      </span>
                      <div
                        className="v2-review-record"
                        data-testid="review-record"
                        data-decision={detail.review.decision ?? ""}
                      >
                        {reviewHasRecord(detail.review) ? (
                          <>
                            <span className="v2-review-k">当前复核</span>
                            <b>
                              {detail.review.decision
                                ? reviewDecisionLabel(detail.review.decision)
                                : detail.review.status_label}
                            </b>
                            <span>复核人：{detail.review.reviewer ?? "—"}</span>
                            <span>时间：{formatReviewDateTime(detail.review.reviewed_at)}</span>
                            <span data-testid="review-record-note">
                              备注：{detail.review.note ?? "（无备注）"}
                            </span>
                          </>
                        ) : (
                          <span>尚未人工复核（当前状态：{detail.review.status_label}）</span>
                        )}
                      </div>
                    </div>

                    <div className="v2-review-action-row">
                      <div className="v2-review-decisions" role="group" aria-label="人工复核动作">
                      {REVIEW_DECISION_OPTIONS.map((option) => {
                        const active = decision === option.decision;
                        return (
                          <button
                            key={option.decision}
                            type="button"
                            className={
                              "v2-review-decision v2-review-decision--" +
                              option.decision +
                              (active ? " is-on" : "")
                            }
                            data-testid={"review-decision-" + option.decision}
                            data-decision={option.decision}
                            aria-pressed={active}
                            title={reviewActionImpact(detail.kind, option.decision)}
                            onClick={() => {
                              setDecision(option.decision);
                              setSubmitError(null);
                              setSuccess(null);
                              setNextTarget(null);
                              setShowImpactDetail(false);
                            }}
                          >
                            <span className="v2-review-decision-icon" aria-hidden="true">
                              {option.decision === "confirmed"
                                ? "✓"
                                : option.decision === "false_positive"
                                  ? "×"
                                  : "↺"}
                            </span>
                            <span className="v2-review-decision-main">
                              <b>{option.label}</b>
                              <span>
                                {reviewActionShortImpact(detail.kind, option.decision, {
                                  level: detail.clue?.level ?? detail.level,
                                  pushStatus: activePushStatus,
                                  linkedClue,
                                })}
                              </span>
                            </span>
                          </button>
                        );
                      })}
                      </div>
                      <button
                        type="button"
                        className="v2-btn is-primary v2-review-submit"
                        data-testid="review-submit"
                        disabled={!decision || submitting}
                        title={!decision ? "请先选择复核动作" : "提交人工复核"}
                        onClick={() => {
                          void submitReview();
                        }}
                      >
                        {submitting
                          ? "提交中…"
                          : decision
                            ? "提交复核：" + reviewDecisionLabel(decision)
                            : "提交复核"}
                      </button>
                    </div>

                    <div className="v2-review-impact" data-testid="review-impact">
                      <div className="v2-review-impact-top">
                        <span className="v2-review-impact-k">{decision ? "选中后" : "动作影响"}</span>
                        <span className="v2-review-impact-main">
                          {decision
                            ? reviewActionShortImpact(detail.kind, decision, {
                                level: detail.clue?.level ?? detail.level,
                                pushStatus: activePushStatus,
                                linkedClue,
                              })
                            : "先选结论；选中后显示具体后果，点「提交复核」才生效。"}
                        </span>
                        <span className="v2-review-foot-links">
                          <button
                            type="button"
                            className="v2-review-linkbtn"
                            data-testid="review-impact-toggle"
                            aria-expanded={showImpactDetail}
                            onClick={() => setShowImpactDetail((value) => !value)}
                          >
                            {showImpactDetail
                              ? "收起说明"
                              : decision
                                ? "完整影响"
                                : "三种结论分别会怎样？"}
                          </button>
                          <button
                            type="button"
                            className="v2-review-note-toggle"
                            aria-expanded={showNote}
                            data-testid="review-note-toggle"
                            onClick={() => setShowNote((value) => !value)}
                          >
                            {showNote ? "收起备注" : note ? "修改备注" : "＋ 添加备注（可选）"}
                          </button>
                        </span>
                      </div>
                      {showImpactDetail ? (
                        <div className="v2-review-impact-detail" data-testid="review-impact-detail">
                          {decision ? <p>{reviewActionImpact(detail.kind, decision)}</p> : null}
                          <p>{reviewImpactSummary(detail.kind)}</p>
                        </div>
                      ) : null}
                    </div>

                    {showNote ? (
                      <div className="v2-review-note-row">
                        <label className="v2-review-note-wrap">
                          <span className="v2-review-k">备注（可选，≤{REVIEW_NOTE_MAX} 字）</span>
                          <span className="v2-review-note-box">
                            <textarea
                              className="v2-review-note"
                              data-testid="review-note"
                              maxLength={REVIEW_NOTE_MAX}
                              rows={1}
                              value={note}
                              placeholder="填写复核备注（可选）；提交后显示在复核记录中"
                              onChange={(event) => {
                                setNote(event.target.value);
                                setSubmitError(null);
                                setSuccess(null);
                              }}
                            />
                            <span className="v2-review-note-count">
                              {note.length}/{REVIEW_NOTE_MAX}
                            </span>
                          </span>
                        </label>
                      </div>
                    ) : null}
                    {submitError ? (
                      <div
                        className="v2-review-error"
                        role="alert"
                        data-testid="review-submit-error"
                      >
                        提交失败：{submitError}
                      </div>
                    ) : null}
                    {success ? (
                      <div
                        className="v2-review-success"
                        role="status"
                        data-testid="review-success"
                      >
                        <span>{success}（已刷新详情与列表）</span>
                        {nextTarget ? (
                          <button
                            type="button"
                            className="v2-btn v2-review-next-btn"
                            data-testid="review-next"
                            onClick={goNext}
                          >
                            下一条待复核 →
                          </button>
                        ) : null}
                      </div>
                    ) : null}
                  </section>
                </>
              ) : null}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}

/** 供 App 传参的类型别名（seed + 左树）。 */
export type { Props as ReviewPanelProps };
