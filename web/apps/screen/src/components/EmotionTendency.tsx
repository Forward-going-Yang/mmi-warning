import {
  TENDENCY_META,
  shouldDisplayTendency,
  tendencyText,
  tendencyTitle,
  type EmotionTendencyData,
} from "../lib/emotion";

interface Props {
  /** null 时不渲染；「平静」不渲染；置信度 ≤50% 不渲染（只显示最高的那一类）。 */
  tendency: EmotionTendencyData | null;
  size?: "sm" | "xs";
}

/**
 * 情绪倾向徽标：一行「主分类 + 置信度」，如「悲伤 99%」。
 * 展示规则（2026-12-04）：
 *   - 只显示排名第一的分类（tendencyOf 取的 primary）；
 *   - 置信度 > 50% 才显示，否则一律不显示；
 *   - 「平静」不显示。
 * 依据 / 排名 / 四维 / 偏离分 / 免责声明仍收在 title 悬浮里（仅对已显示的徽标）。
 */
export function EmotionTendency({ tendency, size = "sm" }: Props) {
  if (!shouldDisplayTendency(tendency)) return null;
  const meta = TENDENCY_META[tendency.state];
  return (
    <span
      className={"emo-badge emo-badge--" + size}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
      title={tendencyTitle(tendency)}
    >
      <span className="emo-badge-dot" aria-hidden="true" />
      {tendencyText(tendency)}
    </span>
  );
}
