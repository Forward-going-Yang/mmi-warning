import { RISK_META } from "@wscf/shared";
import { useEffect, useMemo, useRef, useState } from "react";
import { PanelDock, PanelWindowButtons, usePanelWindow } from "../lib/panelWindow";
import {
  EMPTY_TREE_SELECTION,
  findTreeCell,
  isTreeSelectionEmpty,
  treeSelectionLabel,
  treeStats,
  type TreeArea,
  type TreeInmate,
  type TreeSelection,
} from "../lib/screenTree";
import { Panel } from "./Panel";

interface LeftTreeProps {
  tree: TreeArea[];
  loading: boolean;
  error: string | null;
  /** 与筛选条同源的选中范围（监区 / 监室 / 犯人）。 */
  selection: TreeSelection;
  /** 点击节点过滤中间消息；再次点击同一节点恢复全部。 */
  onSelect: (next: TreeSelection) => void;
  /** 手动刷新树（GET /api/tree）。 */
  onRefresh: () => void;
}

const DOCK_WIDTH = 380;
const DOCK_HEIGHT = 900;

const AREA_KEY = "area:";
const CELL_KEY = "cell:";

/**
 * 左树 · 监区 → 监室 → 犯人（GET /api/tree）。
 * - 点节点过滤中间消息（App 转成 /api/screen/state?area_id=/cell_id=/inmate_id=）；
 * - 折叠箭头只展开/收起，不改变筛选；
 * - 再次点击已选节点恢复全部。
 */
export function LeftTree({ tree, loading, error, selection, onSelect, onRefresh }: LeftTreeProps) {
  const panelWindow = usePanelWindow("监区 · 监室 · 犯人", DOCK_WIDTH, DOCK_HEIGHT);
  const stats = useMemo(() => treeStats(tree), [tree]);
  const scopeLabel = treeSelectionLabel(tree, selection);

  const subtitle = (
    <>
      <b>{stats.areas}</b>
      <span className="sub-sep">·</span>
      <b>{stats.cells}</b>
      <span className="sub-sep">·</span>
      <b>{stats.inmates}</b>
      {scopeLabel ? (
        <>
          <span className="sub-sep">·</span>
          {scopeLabel}
        </>
      ) : null}
    </>
  );

  const body = (
    <TreeBody
      tree={tree}
      loading={loading}
      error={error}
      selection={selection}
      onSelect={onSelect}
    />
  );

  return (
    <>
      <Panel
        rootRef={panelWindow.anchorRef}
        title="监区 · 监室 · 犯人"
        subtitle={subtitle}
        actions={
          <>
            <button type="button" className="ghost-btn" title="刷新监区/监室/犯人树" onClick={onRefresh}>
              刷新
            </button>
            <PanelWindowButtons api={panelWindow} />
          </>
        }
      >
        {body}
      </Panel>
      <PanelDock
        api={panelWindow}
        title="监区 · 监室 · 犯人"
        floatWidth={DOCK_WIDTH}
        floatHeight={DOCK_HEIGHT - 200}
      >
        {body}
      </PanelDock>
    </>
  );
}

interface TreeBodyProps {
  tree: TreeArea[];
  loading: boolean;
  error: string | null;
  selection: TreeSelection;
  onSelect: (next: TreeSelection) => void;
}

function TreeBody({ tree, loading, error, selection, onSelect }: TreeBodyProps) {
  /** 展开态：area:<id> / cell:<id>；只影响折叠，不影响筛选。 */
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  /** R5 密度：树数据首次到达时默认展开全部（之后用户折叠不被重置）。 */
  const autoExpandedRef = useRef(false);
  useEffect(() => {
    if (autoExpandedRef.current || tree.length === 0) return;
    autoExpandedRef.current = true;
    const keys = new Set<string>();
    for (const area of tree) {
      keys.add(AREA_KEY + area.area_id);
      for (const cell of area.cells) keys.add(CELL_KEY + cell.cell_id);
    }
    setExpanded(keys);
  }, [tree]);

  /** 选中变化时自动展开到对应层级（从筛选条/初始化选中时也能看到位置）。 */
  useEffect(() => {
    if (isTreeSelectionEmpty(selection)) return;
    setExpanded((previous) => {
      const next = new Set(previous);
      if (selection.areaId) next.add(AREA_KEY + selection.areaId);
      if (selection.cellId) {
        next.add(CELL_KEY + selection.cellId);
        const located = findTreeCell(tree, selection.cellId);
        if (located) next.add(AREA_KEY + located.area.area_id);
      }
      return next.size === previous.size ? previous : next;
    });
  }, [selection.areaId, selection.cellId, selection.inmateId, tree]);

  const toggle = (key: string) => {
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  if (error && tree.length === 0) {
    return (
      <div className="empty">
        监区树加载失败
        <span className="empty-sub">{error}</span>
      </div>
    );
  }

  if (loading && tree.length === 0) {
    return (
      <div className="empty">
        正在加载监区结构…
        <span className="empty-sub">GET /api/tree</span>
      </div>
    );
  }

  if (tree.length === 0) {
    return (
      <div className="empty">
        暂无监区数据
        <span className="empty-sub">监区/监室/犯人由后台管理维护</span>
      </div>
    );
  }

  const allSelected = isTreeSelectionEmpty(selection);

  return (
    <div className="scroll-area tree">
      <TreeRow
        depth={0}
        kind="all"
        label="全部监区"
        selected={allSelected}
        onClick={() => onSelect(EMPTY_TREE_SELECTION)}
      />

      {tree.map((area) => {
        const areaKey = AREA_KEY + area.area_id;
        const areaOpen = expanded.has(areaKey);
        const areaSelected = !allSelected && selection.areaId === area.area_id && !selection.cellId;
        const areaInmates = area.cells.reduce((sum, cell) => sum + cell.inmates.length, 0);
        return (
          <div className="tree-group" key={area.area_id}>
            <TreeRow
              depth={1}
              kind="area"
              label={area.name}
              badge={area.code ?? undefined}
              count={areaInmates}
              open={areaOpen}
              selected={areaSelected}
              onClick={() =>
                onSelect(
                  areaSelected
                    ? EMPTY_TREE_SELECTION
                    : { areaId: area.area_id, cellId: null, inmateId: null },
                )
              }
              onToggle={() => toggle(areaKey)}
            />
            {areaOpen
              ? area.cells.map((cell) => {
                  const cellKey = CELL_KEY + cell.cell_id;
                  const cellOpen = expanded.has(cellKey);
                  const cellSelected =
                    !allSelected && selection.cellId === cell.cell_id && !selection.inmateId;
                  return (
                    <div className="tree-group" key={cell.cell_id}>
                      <TreeRow
                        depth={2}
                        kind="cell"
                        label={cell.name}
                        badge={cell.status !== "normal" ? cellStatusLabel(cell.status) : undefined}
                        count={cell.inmates.length}
                        open={cellOpen}
                        selected={cellSelected}
                        onClick={() =>
                          onSelect(
                            cellSelected
                              ? EMPTY_TREE_SELECTION
                              : { areaId: area.area_id, cellId: cell.cell_id, inmateId: null },
                          )
                        }
                        onToggle={() => toggle(cellKey)}
                      />
                      {cellOpen
                        ? cell.inmates.map((inmate) => (
                            <InmateRow
                              key={inmate.inmate_id}
                              inmate={inmate}
                              selected={selection.inmateId === inmate.inmate_id}
                              onClick={() =>
                                onSelect(
                                  selection.inmateId === inmate.inmate_id
                                    ? EMPTY_TREE_SELECTION
                                    : {
                                        areaId: area.area_id,
                                        cellId: cell.cell_id,
                                        inmateId: inmate.inmate_id,
                                      },
                                )
                              }
                            />
                          ))
                        : null}
                      {cellOpen && cell.inmates.length === 0 ? (
                        <div className="tree-empty" style={{ paddingLeft: 8 + 3 * 14 }}>
                          该监室暂无犯人
                        </div>
                      ) : null}
                    </div>
                  );
                })
              : null}
            {areaOpen && area.cells.length === 0 ? (
              <div className="tree-empty" style={{ paddingLeft: 8 + 2 * 14 }}>
                该监区暂无监室
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

interface TreeRowProps {
  depth: number;
  kind: "all" | "area" | "cell";
  label: string;
  badge?: string;
  count?: number;
  open?: boolean;
  selected: boolean;
  onClick: () => void;
  onToggle?: () => void;
}

function TreeRow({
  depth,
  kind,
  label,
  badge,
  count,
  open,
  selected,
  onClick,
  onToggle,
}: TreeRowProps) {
  return (
    <div
      className={"tree-row tree-row--" + kind + (selected ? " selected" : "")}
      style={{ paddingLeft: 10 + depth * 14 }}
      role="button"
      tabIndex={0}
      aria-pressed={selected}
      onClick={onClick}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onClick();
        }
        if (event.key === "ArrowRight" && onToggle && !open) onToggle();
        if (event.key === "ArrowLeft" && onToggle && open) onToggle();
      }}
    >
      {onToggle ? (
        <span
          className={"tree-caret" + (open ? " open" : "")}
          role="presentation"
          onClick={(event) => {
            event.stopPropagation();
            onToggle();
          }}
        >
          ▸
        </span>
      ) : (
        <span className="tree-caret tree-caret--none" aria-hidden="true" />
      )}
      <span className="tree-label">{label}</span>
      {badge ? <span className="tree-badge">{badge}</span> : null}
      {typeof count === "number" ? <span className="tree-count">{count}</span> : null}
    </div>
  );
}

interface InmateRowProps {
  inmate: TreeInmate;
  selected: boolean;
  onClick: () => void;
}

function InmateRow({ inmate, selected, onClick }: InmateRowProps) {
  const risk = inmate.risk_level ? RISK_META[inmate.risk_level] : undefined;
  return (
    <div
      className={"tree-row tree-row--inmate" + (selected ? " selected" : "")}
      style={{ paddingLeft: 10 + 3 * 14 }}
      role="button"
      tabIndex={0}
      aria-pressed={selected}
      onClick={onClick}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onClick();
        }
      }}
    >
      <span className="tree-inmate-dot" aria-hidden="true" />
      <span className="tree-label">{inmate.name}</span>
      {risk ? (
        <span className="tree-badge tree-badge--risk" style={{ color: risk.color }}>
          {risk.label}
        </span>
      ) : null}
      {inmate.inmate_no ? <span className="tree-count">{inmate.inmate_no}</span> : null}
    </div>
  );
}

function cellStatusLabel(status: string): string {
  const map: Record<string, string> = {
    abnormal: "异常",
    warning: "关注",
    full: "满员",
    maintenance: "维护",
    offline: "离岗",
  };
  return map[status] ?? status;
}
