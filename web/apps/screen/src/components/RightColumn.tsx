import { ApiError, formatTs, type Level } from "@wscf/shared";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { ClueFeed } from "../hooks/useClues";
import { audioUrl, describeAudioPlaybackError } from "../lib/audio";
import {
  CLUE_LEVEL_META,
  CLUE_STATUS_META,
  contextRoleLabel,
  isCurrentContextRole,
  riskMetaOf,
  toggleLevelFilter,
  type ClueContextRef,
  type ClueCounts,
  type ClueFilters,
  type ClueHighlight,
  type ClueItem,
  type ClueStatusFilter,
} from "../lib/clues";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import { LevelBadge } from "./LevelBadge";
import { Panel } from "./Panel";
import "../styles/related.css";

interface RightColumnProps {
  /** 线索数据源（含筛选后的 clues / 计数 / 监室 / loading / error / review）。 */
  feed: ClueFeed;
  /** 左栏点击带 clue_id 的消息后，滚动并高亮对应线索卡 3 秒。 */
  highlight: ClueHighlight | null;
  onLocateMessage: (clue: ClueItem) => void;
  onReview: (clueId: string) => Promise<void>;
  /** 音频播放失败提示（区分已过期 / 不可用）。 */
  onAudioError: (message: string) => void;

  /** 当前选中线索（底部解释面板展示中）；由 shell 维护。 */
  selectedClueId?: string | null;
  /** 点卡片 = 选中；再点同一张 = 取消（传 null）。 */
  onSelectClue?: (clueId: string | null) => void;

  /**
   * 顶部筛选节点（shell 传入 ClueFilterBar 即可）：
   * - 不传（undefined）：用 filters/counts/feed.rooms/onFiltersChange 内联渲染；
   * - 传 null：不渲染任何筛选（筛选条已由 shell 放在页面顶部）；
   * - 传节点：原样渲染在右栏顶部。
   */
  filterBar?: ReactNode;
  filters?: ClueFilters;
  counts?: ClueCounts;
  onFiltersChange?: (next: ClueFilters) => void;

  /** 覆盖 feed.clues（可选；正常直接用 feed.clues）。 */
  clues?: readonly ClueItem[];
}

const DOCK_WIDTH = 620;
const DOCK_HEIGHT = 980;
const HIGHLIGHT_MS = 3000;

/**
 * 右栏 · 三级判断（线索卡）：
 *   顶部筛选（shell 传入或内联）+ 本地时钟 + 线索卡（等级/风险/依据/上下文/播放/复核/解释）；
 *   点卡片选中 -> shell 在底部展开 ExplanationPanel，并把中间列切到 related.messages。
 */
export function RightColumn({
  feed,
  highlight,
  onLocateMessage,
  onReview,
  onAudioError,
  selectedClueId,
  onSelectClue,
  filterBar,
  filters,
  counts,
  onFiltersChange,
  clues,
}: RightColumnProps) {
  const panelWindow = usePanelWindow("三级判断", DOCK_WIDTH, DOCK_HEIGHT);
  const source = clues ?? feed.clues;
  const list = useMemo(
    () => [...source].sort((a, b) => b.ts - a.ts || a.clue_id.localeCompare(b.clue_id)),
    [source],
  );
  const effectiveCounts = counts ?? feed.counts;
  const selectedId = selectedClueId ?? null;

  const filterNode = useMemo<ReactNode>(() => {
    if (filterBar !== undefined) return filterBar;
    if (!filters || !onFiltersChange) return null;
    return (
      <InlineClueFilter
        filters={filters}
        counts={effectiveCounts}
        rooms={feed.rooms}
        onChange={onFiltersChange}
      />
    );
  }, [filterBar, filters, onFiltersChange, effectiveCounts, feed.rooms]);

  const subtitle =
    "线索卡 · 倒序 · 当前 " +
    list.length +
    " 条" +
    (feed.source === "state" && feed.error ? " · 快照数据" : "") +
    (selectedId ? " · 已选中 1 条" : "");

  const body = (
    <RightBody
      clues={list}
      feed={feed}
      highlight={highlight}
      filterNode={filterNode}
      selectedClueId={selectedId}
      onSelectClue={onSelectClue}
      onLocateMessage={onLocateMessage}
      onReview={onReview}
      onAudioError={onAudioError}
    />
  );

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="三级判断"
        subtitle={subtitle}
        actions={<PanelWindowButtons api={panelWindow} />}
      >
        {body}
      </Panel>
      <PanelDock
        api={panelWindow}
        title="三级判断"
        floatWidth={DOCK_WIDTH}
        floatHeight={DOCK_HEIGHT - 200}
      >
        {body}
      </PanelDock>
    </>
  );
}

interface RightBodyProps {
  clues: ClueItem[];
  feed: ClueFeed;
  highlight: ClueHighlight | null;
  filterNode: ReactNode;
  selectedClueId: string | null;
  onSelectClue?: (clueId: string | null) => void;
  onLocateMessage: (clue: ClueItem) => void;
  onReview: (clueId: string) => Promise<void>;
  onAudioError: (message: string) => void;
}

function RightBody({
  clues,
  feed,
  highlight,
  filterNode,
  selectedClueId,
  onSelectClue,
  onLocateMessage,
  onReview,
  onAudioError,
}: RightBodyProps) {
  const cardRefs = useRef(new Map<string, HTMLElement>());
  const consumedToken = useRef(-1);
  const flashTimer = useRef<number | undefined>(undefined);
  const [flashId, setFlashId] = useState<string | null>(null);

  useEffect(() => {
    return () => window.clearTimeout(flashTimer.current);
  }, []);

  // 左栏点击消息 -> 右栏高亮线索卡；若线索暂未进入当前筛选结果，等下一轮数据到齐再高亮。
  useEffect(() => {
    if (!highlight || highlight.token === consumedToken.current) return;
    if (!clues.some((clue) => clue.clue_id === highlight.clueId)) return;
    consumedToken.current = highlight.token;
    const clueId = highlight.clueId;
    setFlashId(clueId);
    window.clearTimeout(flashTimer.current);
    flashTimer.current = window.setTimeout(() => setFlashId(null), HIGHLIGHT_MS);
    window.requestAnimationFrame(() => {
      cardRefs.current.get(clueId)?.scrollIntoView({ block: "center", behavior: "smooth" });
    });
  }, [highlight, clues]);

  return (
    <>
      {filterNode ? <div className="right-filter">{filterNode}</div> : null}
      {feed.error && clues.length > 0 ? (
        <div className="clue-source-hint">线索接口不可用，当前显示大屏快照数据</div>
      ) : null}
      {clues.length === 0 ? (
        <div className="empty">
          暂无线索
          <span className="empty-sub">
            {feed.loading
              ? "正在加载线索…"
              : feed.error
                ? "线索接口未就绪，等待后端接入…"
                : "需要复核的线索会在这里按时间倒序展示"}
          </span>
        </div>
      ) : (
        <div className="scroll-area clue-list">
          {clues.map((clue) => (
            <ClueCard
              key={clue.clue_id}
              clue={clue}
              flashing={flashId === clue.clue_id}
              selected={selectedClueId === clue.clue_id}
              onSelectClue={onSelectClue}
              cardRef={(element) => {
                if (element) cardRefs.current.set(clue.clue_id, element);
                else cardRefs.current.delete(clue.clue_id);
              }}
              onLocateMessage={onLocateMessage}
              onReview={onReview}
              onAudioError={onAudioError}
            />
          ))}
        </div>
      )}
    </>
  );
}

interface InlineClueFilterProps {
  filters: ClueFilters;
  counts: ClueCounts;
  rooms: readonly string[];
  /** 只改指定字段（{...filters, status}），保留 ClueFilters 上 shell 扩展的字段。 */
  onChange: (next: ClueFilters) => void;
}

const STATUS_OPTIONS: ReadonlyArray<{ value: ClueStatusFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "pending", label: "待复核" },
  { value: "reviewed", label: "已复核" },
];

const LEVEL_OPTIONS: ReadonlyArray<{ level: Level | null; label: string }> = [
  { level: null, label: "全部" },
  { level: 1, label: "L1" },
  { level: 2, label: "L2" },
  { level: 3, label: "L3" },
];

/**
 * 右栏内置紧凑筛选（不依赖 shell 的 ClueFilterBar，避免并行改动互相卡编译）：
 * 状态 / 等级 / 监室 / 仅新线索；监区-监室-犯人由左树点击驱动，demo/area/cell/inmate
 * 这类扩展筛选由 shell 通过 filterBar 插槽传入 ClueFilterBar 提供。
 */
function InlineClueFilter({ filters, counts, rooms, onChange }: InlineClueFilterProps) {
  return (
    <div className="filter-bar">
      <span className="filter-title">
        <span className="filter-title-dot" aria-hidden="true" />
        线索筛选
      </span>

      <div className="filter-group" role="group" aria-label="状态筛选">
        <span className="filter-label">状态</span>
        {STATUS_OPTIONS.map((option) => {
          const active = filters.status === option.value;
          return (
            <button
              key={option.value}
              type="button"
              className={"filter-btn" + (active ? " active" : "")}
              aria-pressed={active}
              onClick={() => onChange({ ...filters, status: option.value })}
            >
              {option.label}
              <span className="filter-btn-count">{counts[option.value]}</span>
            </button>
          );
        })}
      </div>

      <div className="filter-group" role="group" aria-label="等级筛选">
        <span className="filter-label">等级</span>
        {LEVEL_OPTIONS.map((option) => {
          const active =
            option.level === null
              ? filters.levels.length === 0
              : filters.levels.includes(option.level);
          const meta = option.level === null ? null : CLUE_LEVEL_META[option.level];
          const style = meta
            ? {
                color: active ? "#0a0e16" : meta.color,
                background: active ? meta.color : meta.bg,
                borderColor: meta.border,
              }
            : undefined;
          return (
            <button
              key={option.level === null ? "all" : String(option.level)}
              type="button"
              className={"filter-btn filter-btn--level" + (active ? " active" : "")}
              style={style}
              aria-pressed={active}
              title="等级可多选：点按加入/取消；全部清空"
              onClick={() => onChange(toggleLevelFilter(filters, option.level))}
            >
              {option.label}
            </button>
          );
        })}
      </div>

      <label className="filter-group">
        <span className="filter-label">监室</span>
        <select
          className="filter-select"
          value={filters.room ?? ""}
          onChange={(event) =>
            onChange({ ...filters, room: event.target.value ? event.target.value : null })
          }
        >
          <option value="">全部监室</option>
          {rooms.map((room) => (
            <option key={room} value={room}>
              {room}
            </option>
          ))}
        </select>
      </label>

      <div className="filter-group" role="group" aria-label="新线索筛选">
        <button
          type="button"
          className={"filter-btn filter-btn--new" + (filters.onlyNew ? " active" : "")}
          aria-pressed={filters.onlyNew}
          title={
            filters.onlyNew
              ? "当前只显示新规则（判级 v3）线索，点按显示全部线索"
              : "只显示新规则（判级 v3）线索，隐藏旧版无判级线索"
          }
          onClick={() => onChange({ ...filters, onlyNew: !filters.onlyNew })}
        >
          仅新线索(v3)
        </button>
      </div>

      <div className="filter-counts">
        <span>
          待复核 <b className="count-pending">{counts.pending}</b>
        </span>
        <span>
          已复核 <b className="count-reviewed">{counts.reviewed}</b>
        </span>
        {counts.closed > 0 ? <span>关闭 {counts.closed}</span> : null}
        <span>
          共 <b>{counts.all}</b>
        </span>
      </div>
    </div>
  );
}

interface ClueCardProps {
  clue: ClueItem;
  flashing: boolean;
  selected: boolean;
  onSelectClue?: (clueId: string | null) => void;
  cardRef: (element: HTMLElement | null) => void;
  onLocateMessage: (clue: ClueItem) => void;
  onReview: (clueId: string) => Promise<void>;
  onAudioError: (message: string) => void;
}

/**
 * 线索卡（判级 v3）：
 * 等级色块 L1 红 / L2 黄 / L3 灰 + 风险方向 + 犯人/监室/时间 + 状态
 * + 一行 chair_summary + 可展开 context_refs（前一句/当前句/后一句）
 * + 播放（Audio 播放 /api/clues/{id}/audio，再次点击停止）/ 定位到消息 / 解释依据 / 已复核。
 */
function ClueCard({
  clue,
  flashing,
  selected,
  onSelectClue,
  cardRef,
  onLocateMessage,
  onReview,
  onAudioError,
}: ClueCardProps) {
  const [expanded, setExpanded] = useState(false);
  const [reviewing, setReviewing] = useState(false);
  const [reviewError, setReviewError] = useState<string | null>(null);
  const [playing, setPlaying] = useState(false);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const audioFailedRef = useRef(false);
  const selectable = !!onSelectClue;

  /** 停止并释放当前 Audio 对象（再次点击 / 播放结束 / 卸载共用）。 */
  const stopAudio = () => {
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
    setPlaying(false);
  };

  useEffect(() => {
    return () => {
      const element = audioRef.current;
      if (element) {
        element.pause();
        element.removeAttribute("src");
        element.load();
      }
      audioRef.current = null;
    };
  }, []);

  /** 播放失败：停止并取错误体，弹区分过期/不可用的 toast（只报一次）。 */
  const reportAudioFailure = () => {
    if (audioFailedRef.current) return;
    audioFailedRef.current = true;
    stopAudio();
    void describeAudioPlaybackError(clue.clue_id).then(onAudioError);
  };

  const handleAudio = () => {
    if (!clue.audio_available) return;
    if (playing) {
      stopAudio();
      return;
    }
    stopAudio();
    audioFailedRef.current = false;
    setPlaying(true); // 点击即进「播放中…」，缓冲期间再次点击可直接停止
    const element = new Audio(audioUrl(clue.clue_id));
    audioRef.current = element;
    element.onplaying = () => setPlaying(true);
    element.onended = () => stopAudio();
    element.onerror = () => reportAudioFailure();
    element.play().catch(() => reportAudioFailure());
  };

  const levelMeta = clue.level ? CLUE_LEVEL_META[clue.level] : null;
  const statusMeta = CLUE_STATUS_META[clue.grade_status];
  const risk = riskMetaOf(clue);
  const canReview = clue.grade_status === "pending";
  const reviewLabel = canReview
    ? reviewing
      ? "复核中…"
      : "已复核"
    : clue.grade_status === "reviewed"
      ? "已复核 ✓"
      : "已关闭";

  const handleReview = () => {
    if (!canReview || reviewing) return;
    setReviewing(true);
    setReviewError(null);
    onReview(clue.clue_id)
      .catch((err: unknown) => {
        if (err instanceof ApiError && err.status === 401) {
          setReviewError("后端要求登录后才能复核（大屏免登录，等待后端放开或注入 token）");
          return;
        }
        setReviewError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => setReviewing(false));
  };

  /** 卡片空白处点击 = 选中/取消；内部按钮、下拉等交互不触发选中。 */
  const handleCardClick = (event: React.MouseEvent<HTMLElement>) => {
    if (!onSelectClue) return;
    const target = event.target as HTMLElement | null;
    if (target?.closest("button, a, select, input, textarea, audio")) return;
    onSelectClue(selected ? null : clue.clue_id);
  };

  return (
    <article
      className={
        "clue" +
        (clue.level ? " clue--lv" + clue.level : "") +
        (flashing ? " clue--flash" : "") +
        (selectable ? " clue--selectable" : "") +
        (selected ? " clue--selected" : "")
      }
      ref={cardRef}
      style={levelMeta ? { borderLeftColor: levelMeta.color } : undefined}
      onClick={selectable ? handleCardClick : undefined}
      title={
        selectable
          ? selected
            ? "已选中，底部展示判级解释；再次点击收起"
            : "点击查看判级解释（因素占比 / 相关消息）"
          : undefined
      }
    >
      <div className="clue-head">
        <LevelBadge level={clue.level} size="sm" tone="clue" />
        <span className="clue-risk" style={{ color: risk.color }}>
          {risk.label}
        </span>
        <span className="clue-who">
          {clue.inmate_name || "未知犯人"}
          {clue.room ? " · " + clue.room : " · 监室未定"}
        </span>
        <span className="clue-time">{formatTs(clue.ts, false)}</span>
        <span
          className="clue-status"
          style={{
            color: statusMeta.color,
            background: statusMeta.bg,
            borderColor: statusMeta.border,
          }}
        >
          {statusMeta.label}
        </span>
      </div>

      <div className="clue-summary" title={clue.chair_summary ?? undefined}>
        {clue.chair_summary || "（无依据摘要）"}
      </div>

      {clue.time_label || clue.rule_version === "legacy" || clue.evidence.length > 0 ? (
        <div className="clue-chips">
          {clue.time_label ? <span className="clue-chip clue-chip--time">{clue.time_label}</span> : null}
          {clue.rule_version === "legacy" ? (
            <span className="clue-chip clue-chip--legacy" title="旧规则线索，默认被“仅新线索”过滤">
              旧规则
            </span>
          ) : null}
          {clue.evidence.slice(0, 3).map((item, index) => (
            <span
              className="clue-chip"
              key={item.factor + "-" + index}
              title={item.detail || item.label}
            >
              {item.label}
            </span>
          ))}
        </div>
      ) : null}

      {expanded ? <ClueContext refs={clue.context_refs} /> : null}

      <div className="clue-actions">
        <button
          type="button"
          className={"clue-btn clue-btn--audio" + (playing ? " active" : "")}
          disabled={!clue.audio_available}
          aria-pressed={playing}
          title={
            !clue.audio_available
              ? "无音频"
              : playing
                ? "停止播放"
                : "播放该线索的音频片段（边缘保留 7 天）"
          }
          onClick={handleAudio}
        >
          {!clue.audio_available ? "无音频" : playing ? "播放中…" : "播放"}
        </button>
        <button
          type="button"
          className="clue-btn"
          title="在左栏实时消息中定位并高亮最接近的一句"
          onClick={() => onLocateMessage(clue)}
        >
          定位到消息
        </button>
        {onSelectClue ? (
          <button
            type="button"
            className={"clue-btn clue-btn--explain" + (selected ? " active" : "")}
            aria-pressed={selected}
            title={
              selected
                ? "收起底部判级解释面板，恢复全部消息"
                : "在底部解释面板查看因素占比与相关消息"
            }
            onClick={() => onSelectClue(selected ? null : clue.clue_id)}
          >
            {selected ? "收起解释" : "解释依据"}
          </button>
        ) : null}
        {clue.context_refs.length > 0 ? (
          <button
            type="button"
            className={"clue-btn" + (expanded ? " active" : "")}
            aria-expanded={expanded}
            onClick={() => setExpanded((previous) => !previous)}
          >
            {expanded ? "收起上下文" : "展开上下文"}
          </button>
        ) : null}
        <button
          type="button"
          className={"clue-btn clue-btn--review" + (canReview ? "" : " done")}
          disabled={!canReview || reviewing}
          title={canReview ? "标记为已复核" : "该线索已处理"}
          onClick={handleReview}
        >
          {reviewLabel}
        </button>
      </div>

      {reviewError ? <div className="clue-error">复核失败：{reviewError}</div> : null}
    </article>
  );
}

function ClueContext({ refs }: { refs: ClueContextRef[] }) {
  if (refs.length === 0) {
    return <div className="clue-context clue-context--empty">（无上下文引用）</div>;
  }
  return (
    <div className="clue-context">
      {refs.map((ref, index) => (
        <div
          key={index}
          className={"clue-context-row" + (isCurrentContextRole(ref.role) ? " current" : "")}
        >
          <span className="clue-context-role">{contextRoleLabel(ref.role)}</span>
          {ref.ts !== null ? (
            <span className="clue-context-time">{formatTs(ref.ts, false)}</span>
          ) : null}
          <span className="clue-context-text">{ref.text || "（空）"}</span>
        </div>
      ))}
    </div>
  );
}
