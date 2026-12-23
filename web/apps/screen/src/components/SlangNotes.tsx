import { useId, useState } from "react";
import type { SlangMatchType, SlangNote } from "../lib/clues";

/** 命中方式徽标：词表命中（强调色青）/ 语义命中（别色紫）；与正文高亮同口径。 */
const MATCH_META: Record<SlangMatchType, { label: string; className: string }> = {
  exact: { label: "词表命中", className: "msg-slang-badge--exact" },
  semantic: { label: "语义命中", className: "msg-slang-badge--semantic" },
};

/** 语料类别 -> 中文；未收录的类别原样展示（只有后端返回 category 时才渲染）。 */
const CATEGORY_LABEL: Record<string, string> = {
  escape: "脱逃",
  contraband: "违禁品",
  violence: "暴力",
  assault: "暴力",
  suicide: "自杀",
  self_harm: "自伤",
  lookout: "望风",
  meeting: "接头",
  drugs: "毒品",
  gambling: "赌博",
  order: "秩序",
};

function categoryLabel(category: string): string {
  const key = category.trim().toLowerCase();
  return CATEGORY_LABEL[key] ?? category;
}

interface SlangNotesProps {
  /** normalizeSlangNotes 的结果：已按 term 去重、词表命中在语义命中之前。 */
  notes: SlangNote[];
}

/**
 * 黑话注释：一行摘要（黑话 N 项 · 仅注释（0 分））+ 默认展开的明细。
 *
 * - 明细每项一行：[类型徽标][词 → 含义][类别?]；词表命中排在语义命中之前；
 * - 右侧灰字「不参与定级」：黑话 0 分、恒定不参与判级，避免值班员误当作风险证据；
 * - 摘要可点击/键盘展开收起，点击不冒泡（消息卡本身可能承载「选中线索」点击）；
 * - 无黑话时调用方不渲染本组件，保持「无黑话 = 无节点」。
 */
export function SlangNotes({ notes }: SlangNotesProps) {
  const [open, setOpen] = useState(true);
  const detailId = useId();
  if (notes.length === 0) return null;

  return (
    <section className="msg-slang" aria-label="黑话注释（仅注释，不参与定级）">
      <button
        type="button"
        className="msg-slang-summary"
        aria-expanded={open}
        aria-controls={detailId}
        title={open ? "收起黑话明细" : "展开黑话明细"}
        onClick={(event) => {
          // 消息卡可点击（选中/反选线索）时，展开操作不能冒泡触发选中。
          event.stopPropagation();
          setOpen((value) => !value);
        }}
        onKeyDown={(event) => event.stopPropagation()}
      >
        <span className="msg-slang-summary-text">
          黑话 <span className="msg-slang-count">{notes.length} 项</span>
          {" · 仅注释（0 分）"}
        </span>
        <span className="msg-slang-summary-side">
          <span className="msg-slang-excluded">不参与定级</span>
          <span className="msg-slang-chevron" aria-hidden="true" />
        </span>
      </button>

      {open ? (
        <ul className="msg-slang-list" id={detailId}>
          {notes.map((note) => {
            const meta = MATCH_META[note.matchType];
            return (
              <li key={note.term} className="msg-slang-row">
                <span className={"msg-slang-badge " + meta.className}>{meta.label}</span>
                <span className="msg-slang-body">
                  <span className="msg-slang-term">{note.term}</span>
                  {note.meaning ? (
                    <>
                      <span className="msg-slang-arrow" aria-hidden="true">
                        →
                      </span>
                      <span className="msg-slang-meaning">{note.meaning}</span>
                    </>
                  ) : null}
                  {note.category ? (
                    <span className="msg-slang-category">
                      <span className="msg-slang-category-sep" aria-hidden="true">
                        ·
                      </span>
                      {categoryLabel(note.category)}
                    </span>
                  ) : null}
                </span>
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}
