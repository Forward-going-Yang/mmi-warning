import {
  DEVIATION_META,
  deviationText,
  deviationTitle,
  type DeviationBadgeData,
} from "../lib/emotion";

interface Props {
  /** null 时不渲染（如犯人卡还没有任何消息记录）；消息行必须有三态之一。 */
  deviation: DeviationBadgeData | null;
  size?: "sm" | "xs";
  /** 是否展示偏离分；犯人卡片只显示标签，分数放 title。 */
  showScore?: boolean;
}

/**
 * 偏离徽标（R1 三态常显）：亢奋（偏高，橙红）/ 低落（偏低，蓝）/ 正常（绿）。
 *
 * - 每条消息必须有且只有三态之一：未评估 / 无基线 / 旧数据在 deviationOf 里
 *   已归一为「正常」，这里再兜底一次（不再 return null 隐藏徽标）；
 * - 分数存在就一直显示（「正常」无分数时不带分数），悬停补充四维明细；
 * - 颜色延续原契约：橙 / 蓝 / 绿。
 */
export function DeviationBadge({ deviation, size = "sm", showScore = true }: Props) {
  if (!deviation) return null;
  // 防御：历史数据仍可能带「未评估」标签，按「正常」渲染（绿色、不带分数）。
  const data: DeviationBadgeData =
    deviation.label === "未评估"
      ? { ...deviation, label: "正常", score: null }
      : deviation;
  const meta = DEVIATION_META[data.label];
  return (
    <span
      className={"dev-badge dev-badge--" + size}
      style={{ color: meta.color, background: meta.bg, borderColor: meta.border }}
      title={deviationTitle(data)}
    >
      <span className="dev-badge-dot" aria-hidden="true" />
      {deviationText(data, showScore)}
    </span>
  );
}
