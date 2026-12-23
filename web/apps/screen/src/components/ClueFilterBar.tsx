import type { Level } from "@wscf/shared";
import type { CSSProperties } from "react";
import {
  CLUE_LEVEL_META,
  toggleLevelFilter,
  withClueFilters,
  type ClueCounts,
  type ClueDemoFilter,
  type ClueFilters,
  type ClueStatusFilter,
} from "../lib/clues";
import { findTreeArea, findTreeCell, type TreeArea } from "../lib/screenTree";

/**
 * 线索筛选（右栏顶部/整页顶栏两用）：
 *   监区 / 监室 / 犯人 / 等级 / 状态 / demo 案例 / 仅新线索 + 计数。
 * 选中范围与左树同源（filters.areaId/cellId/inmateId），下拉改动也回写同一份筛选状态。
 */
interface Props {
  filters: ClueFilters;
  counts: ClueCounts;
  /** 左树数据：监区/监室/犯人下拉选项来源。 */
  tree: readonly TreeArea[];
  /** 树接口未就绪时的监室文本兜底选项。 */
  rooms?: readonly string[];
  onChange: (next: ClueFilters) => void;
  /** panel：右栏内纵向紧凑排版；bar：整页顶部横向（默认）。 */
  layout?: "bar" | "panel";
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

const DEMO_OPTIONS: ReadonlyArray<{ value: ClueDemoFilter; label: string }> = [
  { value: "all", label: "全部" },
  { value: "real", label: "非演示" },
];

interface Option {
  value: string;
  label: string;
}

export function ClueFilterBar({
  filters,
  counts,
  tree,
  rooms = [],
  onChange,
  layout = "bar",
}: Props) {
  const panel = layout === "panel";
  const area = findTreeArea(tree, filters.areaId);
  const cellLocated = findTreeCell(tree, filters.cellId);

  const areaOptions: Option[] = tree.map((item) => ({
    value: item.area_id,
    label: item.code ? item.name + "（" + item.code + "）" : item.name,
  }));

  const cellSource = area ? area.cells : tree.flatMap((item) => item.cells);
  const cellOptions: Option[] = cellSource.map((cell) => ({
    value: cell.cell_id,
    label: area ? cell.name : areaNameOf(tree, cell.cell_id) + " · " + cell.name,
  }));

  const inmateSource = cellLocated
    ? cellLocated.cell.inmates
    : area
      ? area.cells.flatMap((cell) => cell.inmates)
      : tree.flatMap((item) => item.cells.flatMap((cell) => cell.inmates));
  const inmateOptions: Option[] = inmateSource.map((inmate) => ({
    value: inmate.inmate_id,
    label: inmate.inmate_no ? inmate.name + "（" + inmate.inmate_no + "）" : inmate.name,
  }));

  const hasScope = !!(filters.areaId || filters.cellId || filters.inmateId);
  /** 右栏紧凑排版：两列网格，省出线索卡高度。 */
  const rootStyle: CSSProperties | undefined = panel
    ? {
        display: "grid",
        gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
        gap: "6px 8px",
        padding: "10px 12px",
        zIndex: 10,
      }
    : undefined;
  const span2Style: CSSProperties | undefined = panel ? { gridColumn: "1 / -1" } : undefined;
  const groupStyle: CSSProperties | undefined = panel
    ? { display: "flex", alignItems: "center", gap: 6, minWidth: 0 }
    : undefined;
  const wideGroupStyle: CSSProperties | undefined = panel
    ? { display: "flex", alignItems: "center", gap: 6, minWidth: 0, flexWrap: "wrap", ...span2Style }
    : undefined;
  const selectStyle: CSSProperties | undefined = panel
    ? { flex: "1 1 auto", minWidth: 0 }
    : undefined;
  const labelStyle: CSSProperties | undefined = panel
    ? { flex: "0 0 32px", textAlign: "right", fontSize: 11 }
    : undefined;

  return (
    <div className="filter-bar" style={rootStyle} role="group" aria-label="线索筛选">
      <span className="filter-title" style={panel ? { ...span2Style, paddingBottom: 2 } : undefined}>
        <span className="filter-title-dot" aria-hidden="true" />
        线索筛选
      </span>

      <label className="filter-group" style={groupStyle}>
        <span className="filter-label" style={labelStyle}>
          监区
        </span>
        <select
          className="filter-select"
          style={selectStyle}
          value={filters.areaId ?? ""}
          onChange={(event) =>
            onChange(withClueFilters(filters, { areaId: event.target.value || null }))
          }
        >
          <option value="">全部监区</option>
          {areaOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>

      {cellOptions.length > 0 ? (
        <label className="filter-group" style={groupStyle}>
          <span className="filter-label" style={labelStyle}>
            监室
          </span>
          <select
            className="filter-select"
            style={selectStyle}
            value={filters.cellId ?? ""}
            onChange={(event) =>
              onChange(withClueFilters(filters, { cellId: event.target.value || null }))
            }
          >
            <option value="">全部监室</option>
            {cellOptions.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
      ) : rooms.length > 0 ? (
        <label className="filter-group" style={groupStyle}>
          <span className="filter-label" style={labelStyle}>
            监室
          </span>
          <select
            className="filter-select"
            style={selectStyle}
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
      ) : null}

      <label className="filter-group" style={groupStyle}>
        <span className="filter-label" style={labelStyle}>
          犯人
        </span>
        <select
          className="filter-select"
          style={selectStyle}
          value={filters.inmateId ?? ""}
          onChange={(event) =>
            onChange(withClueFilters(filters, { inmateId: event.target.value || null }))
          }
        >
          <option value="">全部犯人</option>
          {inmateOptions.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>

      {hasScope ? (
        <button
          type="button"
          className="filter-btn filter-btn--clear"
          title="清除监区/监室/犯人筛选，恢复全部消息与线索"
          onClick={() =>
            onChange(withClueFilters(filters, { areaId: null, cellId: null, inmateId: null }))
          }
          style={panel ? { flex: "0 0 auto" } : undefined}
        >
          清除范围
        </button>
      ) : null}

      <div
        className="filter-group"
        style={wideGroupStyle}
        role="group"
        aria-label="等级筛选"
      >
        <span className="filter-label" style={labelStyle}>
          等级
        </span>
        {LEVEL_OPTIONS.map((option) => {
          const active =
            option.level === null
              ? filters.levels.length === 0
              : filters.levels.includes(option.level);
          const meta = option.level === null ? null : CLUE_LEVEL_META[option.level];
          const style: CSSProperties | undefined = meta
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

      <div className="filter-group" style={wideGroupStyle} role="group" aria-label="状态筛选">
        <span className="filter-label" style={labelStyle}>
          状态
        </span>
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

      <label className="filter-group" style={groupStyle}>
        <span className="filter-label" style={labelStyle}>
          demo
        </span>
        <select
          className="filter-select"
          style={selectStyle}
          value={filters.demo}
          onChange={(event) =>
            onChange({ ...filters, demo: event.target.value as ClueDemoFilter })
          }
        >
          {DEMO_OPTIONS.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>

      <div className="filter-group" style={wideGroupStyle} role="group" aria-label="新线索筛选">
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

      <div
        className="filter-counts"
        style={panel ? { marginLeft: 0, paddingTop: 2, flexWrap: "wrap", gap: 10, ...span2Style } : undefined}
      >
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

function areaNameOf(tree: readonly TreeArea[], cellId: string): string {
  const located = findTreeCell(tree, cellId);
  return located ? located.area.name : "";
}
