import { LEVEL_META, type Level } from "@wscf/shared";
import { CLUE_LEVEL_META } from "../lib/clues";

interface Props {
  level: Level | null;
  size?: "sm" | "md";
  /**
   * 配色口径：
   * - level（默认）：共享包 LEVEL_META（L3 绿），用于历史犯人卡等旧位置；
   * - clue：判级 v3 线索卡（L1 红 / L2 黄 / L3 灰）。
   */
  tone?: "level" | "clue";
}

/**
 * 三档等级徽标。
 * level 为 null（正常消息 / 未分级）时不渲染：正常消息白字、不能用「—」占位，
 * 避免大屏出现空徽标或被误读成等级。
 */
export function LevelBadge({ level, size = "md", tone = "level" }: Props) {
  if (!level) return null;
  const meta = tone === "clue" ? CLUE_LEVEL_META[level] : LEVEL_META[level];
  return (
    <span
      className={"lv-badge lv-badge--" + size}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
    >
      {meta.label}
    </span>
  );
}
