import { Fragment } from "react";
import type { SlangMatchType, SlangNote } from "../lib/clues";

/** 命中方式 -> 正文高亮样式与提示文案（与注释区徽标同口径）。 */
const MATCH_META: Record<SlangMatchType, { className: string; label: string }> = {
  exact: { className: "slang-hit slang-hit--exact", label: "词表命中" },
  semantic: { className: "slang-hit slang-hit--semantic", label: "语义命中" },
};

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

interface Props {
  text: string;
  slang: SlangNote[];
}

/**
 * 正文中的黑话命中词：淡底 + 虚线下划线（词表命中青 / 语义命中紫），
 * hover 用原生 title 提示「命中方式 · 词：含义」；长词优先匹配，其余文本原样输出。
 */
export function SlangText({ text, slang }: Props) {
  /** term -> 注释：同一词只保留第一条，供高亮时取含义与命中方式。 */
  const notes = new Map<string, SlangNote>();
  for (const note of slang) {
    if (note.term && !notes.has(note.term)) notes.set(note.term, note);
  }
  const terms = Array.from(notes.keys()).sort((a, b) => b.length - a.length);
  if (!text) return <>{text}</>;
  if (terms.length === 0) return <>{text}</>;

  const pattern = new RegExp("(" + terms.map(escapeRegExp).join("|") + ")", "g");
  const parts = text.split(pattern);

  return (
    <>
      {parts.map((part, index) => {
        if (index % 2 === 0) return part ? <Fragment key={index}>{part}</Fragment> : null;
        const note = notes.get(part);
        const meta = MATCH_META[note?.matchType ?? "exact"];
        return (
          <span key={index} className={meta.className} title={hitTitle(part, note)}>
            {part}
          </span>
        );
      })}
    </>
  );
}

/** hover 提示：命中方式 + 词 + 含义（缺含义时只给词，不伪造解释）。 */
function hitTitle(term: string, note: SlangNote | undefined): string {
  const label = note ? MATCH_META[note.matchType].label : MATCH_META.exact.label;
  const head = "黑话 · " + label + "｜" + term;
  return note && note.meaning ? head + "：" + note.meaning : head;
}
