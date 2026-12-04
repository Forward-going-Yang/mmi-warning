import {
  DEVIATION_META,
  deviationText,
  type DeviationBadgeData,
} from "../lib/emotion";

interface Props {
  /** null 时不渲染（无基线 / 空 emotion / 旧标签）。 */
  deviation: DeviationBadgeData | null;
  size?: "sm" | "xs";
  /** 是否展示偏离分；犯人卡片只显示标签，分数放 title。 */
  showScore?: boolean;
}

const HINT = "相对个人正常水平的偏离，仅供参考、需人工复核，不自动报警";

/** 偏离徽标：亢奋（橙红）/ 低落（蓝）/ 正常（绿），可带一位小数的偏离分。 */
export function DeviationBadge({ deviation, size = "sm", showScore = true }: Props) {
  if (!deviation) return null;
  const meta = DEVIATION_META[deviation.label];
  const text = deviationText(deviation, showScore);
  const scoreText =
    deviation.score === null ? "无偏离分" : "偏离分 " + deviation.score.toFixed(1);
  return (
    <span
      className={"dev-badge dev-badge--" + size}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
      title={text + "（" + scoreText + "）：" + HINT}
    >
      <span className="dev-badge-dot" aria-hidden="true" />
      {text}
    </span>
  );
}
