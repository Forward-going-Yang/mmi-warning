import {
  CLUE_LEVEL_META,
  type ClueCounts,
  type ClueFilters,
  type ClueLevelFilter,
  type ClueStatusFilter,
} from "../lib/clues";

interface Props {
  filters: ClueFilters;
  counts: ClueCounts;
  rooms: string[];
  onChange: (next: ClueFilters) => void;
}

const STATUS_OPTIONS: ReadonlyArray<{ value: ClueStatusFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "pending", label: "待复核" },
  { value: "reviewed", label: "已复核" },
];

const LEVEL_OPTIONS: ReadonlyArray<{ value: ClueLevelFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: 1, label: "L1" },
  { value: 2, label: "L2" },
  { value: 3, label: "L3" },
];

/**
 * 顶部线索筛选：状态（全部/待复核/已复核）、等级（全部/L1/L2/L3）、监室（数据唯一值）+ 计数。
 * 只过滤右栏线索卡，不影响左栏实时消息。
 */
export function ClueFilterBar({ filters, counts, rooms, onChange }: Props) {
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
          const active = filters.level === option.value;
          const meta = option.value === "all" ? null : CLUE_LEVEL_META[option.value];
          const style = meta
            ? {
                color: active ? "#0a0e16" : meta.color,
                background: active ? meta.color : meta.bg,
                borderColor: meta.border,
              }
            : undefined;
          return (
            <button
              key={String(option.value)}
              type="button"
              className={"filter-btn filter-btn--level" + (active ? " active" : "")}
              style={style}
              aria-pressed={active}
              onClick={() => onChange({ ...filters, level: option.value })}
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
