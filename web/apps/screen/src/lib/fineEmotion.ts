/**
 * 情绪细标签（7 类，单标签）。
 *
 * 规则（产品口径）：**个人声学基线是主标准**——先由基线偏离定“高唤醒 / 低唤醒 / 接近 / 未知”：
 *   高唤醒 → 家族锁定 紧张/焦虑、愤怒/敌对、恐惧、喜悦/兴奋；声学默认（紧张/愤怒），文本仅同族辅助；
 *   低唤醒 → 家族锁定 悲伤/低落、疲惫/麻木；声学默认悲伤，文本仅同族辅助；
 *   接近基线 / 无基线 → “平静”。
 * 文本词表只做“辅助细分”，不改变声学高/低唤醒；不显示“不确定”，只打一个标签。
 * 页面只显示最终一个标签，不显示分数/置信度；分数只在本模块内用于取最高。
 *
 * 说明：这是 M1 的可解释规则层，先用于呈现验证；后续用标注样本校准/迁到后端。
 */

export type FineEmotionLabel =
  | "愤怒/敌对"
  | "紧张/焦虑"
  | "恐惧"
  | "喜悦/兴奋"
  | "悲伤/低落"
  | "疲惫/麻木"
  | "平静";

export const FINE_EMOTION_LABELS: readonly FineEmotionLabel[] = [
  "愤怒/敌对",
  "紧张/焦虑",
  "恐惧",
  "喜悦/兴奋",
  "悲伤/低落",
  "疲惫/麻木",
  "平静",
];

export type FineEmotionFamily = "high" | "low" | "near" | "unknown";

export interface FineEmotionDetailInput {
  level?: string | null;
  deviation?: number | null;
  dims?: Record<string, { z?: number | null; level?: string | null; change?: string | null }> | null;
}

export interface FineEmotionInput {
  text?: string | null;
  /** 现网内部粗层（仅作为声学唤醒线索，不展示）。 */
  emotion?: string | null;
  emotionScore?: number | null;
  detail?: FineEmotionDetailInput | null;
}

export interface FineEmotionContext {
  /** 同一会话前 1–2 句，用于防御性否认/冲突语境。 */
  prev?: readonly string[];
}

export interface FineEmotionMeta {
  color: string;
  bg: string;
  border: string;
}

export const FINE_EMOTION_META: Record<FineEmotionLabel, FineEmotionMeta> = {
  "愤怒/敌对": { color: "#ff7a5c", bg: "rgba(255, 122, 92, 0.14)", border: "rgba(255, 122, 92, 0.5)" },
  "紧张/焦虑": { color: "#f5b942", bg: "rgba(245, 185, 66, 0.14)", border: "rgba(245, 185, 66, 0.5)" },
  "恐惧": { color: "#c9a6ff", bg: "rgba(201, 166, 255, 0.14)", border: "rgba(201, 166, 255, 0.5)" },
  "喜悦/兴奋": { color: "#ffd45c", bg: "rgba(255, 212, 92, 0.13)", border: "rgba(255, 212, 92, 0.5)" },
  "悲伤/低落": { color: "#6bb6ff", bg: "rgba(107, 182, 255, 0.14)", border: "rgba(107, 182, 255, 0.5)" },
  "疲惫/麻木": { color: "#a9b7c8", bg: "rgba(169, 183, 200, 0.13)", border: "rgba(169, 183, 200, 0.45)" },
  "平静": { color: "#3ddc97", bg: "rgba(61, 220, 151, 0.12)", border: "rgba(61, 220, 151, 0.42)" },
};

export interface FineEmotionResult {
  label: FineEmotionLabel;
  family: FineEmotionFamily;
  /** 是否存在可用于判断的声学记录（无基线/未评估则 false）。 */
  hasEvidence: boolean;
}

type CueKey = "hostile" | "fear" | "anxiety" | "joy" | "sad" | "fatigue" | "defensive";

interface CueRule {
  key: CueKey;
  re: RegExp;
  weight: number;
}

/**
 * 文本证据词表。
 * 仅用于“显式表达”的倾向；不是情感词典穷举。规则明确、可解释、可增删。
 * 注意：这些词只用于选细标签，不参与风险定级（判级仍由线索链路决定）。
 */
const CUE_RULES: readonly CueRule[] = [
  // 愤怒/敌对：直接威胁、冲突、压制、辱骂
  { key: "hostile", weight: 1.0, re: /弄死|打死|杀了|杀掉|砍死|捅死|揍你|收拾你|你等着|等着瞧|小心点|别逼我|再敢|试试看|信不信|闭嘴|滚开|滚蛋|我操|卧槽|操你|草泥马|他妈的|妈的|傻逼|贱人|干死|整死|废了你|找你算账|挑衅|骂人|愤怒|生气|恼火|气死|气愤|火大|发火|发怒|恼怒|不爽|敌意|仇恨|恨|找打|欠揍|找死|去死|警告你|最后警告|别惹我|你算什么东西|什么东西|想打|想揍|想骂/g },
  // 轻度冲突：制止/不耐烦；与高唤醒同时出现才归“愤怒/敌对”
  { key: "hostile", weight: 0.7, re: /你小点声|小点声|别吵|少废话|别废话|烦不烦|少管|关你什么事|放开我|松开/g },
  // 恐惧：明确害怕/求饶/被威胁
  { key: "fear", weight: 1.0, re: /害怕|恐惧|惊恐|畏惧|救命|别打我|别过来|别碰我|求求你|放过我|别伤害|别杀|饶了我|吓死|吓人|要杀我|打死我|我怕|好怕|很怕|怕得|怕死|不敢/g },
  // 紧张/焦虑：担忧、求助、不安
  { key: "anxiety", weight: 0.9, re: /怎么办|担心|紧张|不安|心慌|心跳|手抖|会不会|万一|出事|焦虑|急死|坐立不安|心里没底|慌了|着急|急躁|发愁|愁|压力|喘不过气|脑子乱|胡思乱想|想太多|七上八下|忐忑|冷静不下来|如何是好|慌张/g },
  { key: "anxiety", weight: 0.7, re: /睡不着|睡不好|失眠|不敢|求|帮帮我|别告诉/g },
  // 喜悦/兴奋
  { key: "joy", weight: 1.0, re: /开心|高兴|喜悦|快乐|愉快|太好了|好耶|太棒|好棒|真棒|哈哈|喜欢|舒服|轻松|好玩|有意思|不错|笑死|满意|放心了|期待|终于|乐呵|美滋滋|幸福|兴奋|激动|惊喜|爽|乐/g },
  // 悲伤/低落
  { key: "sad", weight: 1.0, re: /悲伤|难过|伤心|低落|沮丧|失落|忧郁|郁闷|压抑|憋屈|委屈|心酸|痛苦|难受|煎熬|绝望|没希望|没盼头|看不到希望|没意义|活着没意思|不想活|活不下去|不下去了|过不下去|撑不下去|不想过了|受够了|受不了了|我受不了|每天这个样子|这样的日子|想死|想消失|想离开|想回家|想走了|解脱|对不起|都是我的错|没人理|没人管|没人在乎|没人懂|没人理解|没人关心|不用管我|别管我|说了也没用|孤独|寂寞|被抛弃|被嫌弃|被针对|欺负|不公平|凭什么|为什么都怪我|放弃|心累|崩溃|熬不住|熬不下去|没救了|完了(?!之后)|拖累|连累|不想说话|不想出门|不想见人|躲起来|逃避|不想面对|心里堵|堵得慌|空落落|想哭|哭|眼泪|哽咽|鼻子酸|情绪低落|心情不好/g },
  { key: "sad", weight: 0.75, re: /没意思|无所谓|算了|撑不住|活该|太累|好累/g },
  // 隐晦的失落/被生活磨：不只靠“悲伤/难过”字面
  { key: "sad", weight: 0.9, re: /眼神没有以前亮|眼神都没有以前|没以前亮|被生活催|生活催|人都是会变的|沧桑|回不去/g },
  // 疲惫/麻木
  { key: "fatigue", weight: 1.0, re: /不想动|不想干|没力气|没劲|困|失眠|疲惫|疲倦|乏|乏力|没精神|提不起劲|懒得|不想说话|累了|撑不住|熬夜|没休息好|困倦|劳累|透支|头疼|头痛|没胃口|吃不下|不想吃/g },
  { key: "fatigue", weight: 0.95, re: /睡不好|睡不着|没意思|无所谓|随便|就这样吧|麻木/g },
  // 防御性否认（高唤醒时更像紧张/压抑；低唤醒时单独出现不硬判）
  { key: "defensive", weight: 0.8, re: /我没事|没事的?|不用管我|别管我|不用你管|别问了|知道了|我很好|我能有什么事|别担心|不用担心|你们不用管|不用操心|别操心|我还行|我还可以/g },
];

const CONTEXT_CONCERN_RE = /没事吧|怎么了|担心|要不要|真没事|你这两天|话少|提一句|别这样|冷静|小点声|求|还好吗|不舒服|有心事|别难过|怎么了/g;
const CONTEXT_CONFLICT_RE = /闭嘴|吵|打|弄死|滚|烦|小点声|骂|别喊|冷静|放开/g;
const CONTEXT_SAD_RE = /睡不好|不想干|说了没用|难过|想哭|不用管|别管|唉|累|低落|没事/g;

/**
 * 转述 / 影视 / 假设 / 玩笑：不把内容当成说话人当前情绪。
 * 高确定度优先：转述/影视/假设/玩笑不细分，按产品口径归“平静”。
 */
const REPORTED_OR_FICTION_RE = /他说|她说|跟我说|告诉我|别人说|听说|电视剧|电影|演的|拍的|剧情|开玩笑|笑死/g;

/** 显式负面心情：否定剔除后补回 sad（如“不开心/心情不好”）。 */
const NEGATIVE_MOOD_RE = /不开心|不高兴|不快乐|不痛快|不舒服|心情不好|情绪不好|状态不好|心情差|情绪差|压力大/g;

/**
 * 否定/安抚语境直接剔除，不把“我不害怕 / 别担心 / 不累”当成对应情绪。
 * （只剔除显式否定；复杂反讽归“平静”。）
 */
const NEGATED_CUE_RE = /(?:不|没|别|不要|不用|并非|不是|没有)(?:太|很|怎么)?(?:害怕|怕|担心|紧张|着急|难过|伤心|生气|累|困|烦|恨|想哭|开心|高兴|喜欢|舒服|绝望|孤独|委屈|想死|不想活)/g;

const MIN_SCORE = 0.9;
const TOP_GAP = 0.2;

function textOf(value: unknown): string {
  return typeof value === "string" ? value.replace(/\s+/g, " ").trim() : "";
}

function countMatches(text: string, re: RegExp): number {
  if (!text) return 0;
  try {
    const flags = re.flags.includes("g") ? re.flags : re.flags + "g";
    const matches = text.match(new RegExp(re.source, flags));
    return matches ? matches.length : 0;
  } catch {
    return 0;
  }
}

function familyFromInput(input: FineEmotionInput): FineEmotionFamily {
  const coarse = textOf(input.emotion);
  if (coarse === "亢奋") return "high";
  if (coarse === "低落") return "low";
  if (coarse === "正常") return "near";
  if (coarse && coarse !== "未评估") {
    // 旧英文标签/脏数据不当作声学证据
  }
  const detail = input.detail;
  if (!detail) return "unknown";
  const level = textOf(detail.level).toLowerCase();
  if (level === "warn" || level === "alarm") {
    const dir = directionFromDims(detail.dims);
    if (dir !== null) {
      if (dir >= 0.5) return "high";
      if (dir <= -0.5) return "low";
    }
  }
  if (level === "normal" || level === "ok") return "near";
  return "unknown";
}

function directionFromDims(
  dims: Record<string, { z?: number | null }> | null | undefined,
): number | null {
  if (!dims) return null;
  const pick = (key: string): number => {
    const value = dims[key]?.z;
    return typeof value === "number" && Number.isFinite(value) ? value : 0;
  };
  return pick("pitch") * 0.5 + pick("intonation") * 0.3 + pick("loudness") * 0.2;
}

function hasEvidenceOf(input: FineEmotionInput): boolean {
  const coarse = textOf(input.emotion);
  if (coarse === "亢奋" || coarse === "低落" || coarse === "正常") return true;
  if (input.detail) {
    const level = textOf(input.detail.level).toLowerCase();
    if (level === "warn" || level === "alarm" || level === "normal" || level === "ok") return true;
    if (typeof input.detail.deviation === "number") return true;
  }
  return false;
}

function pickLabel(
  candidates: ReadonlyArray<readonly [FineEmotionLabel, number]>,
  minScore = MIN_SCORE,
  topGap = TOP_GAP,
): FineEmotionLabel | null {
  const sorted = candidates
    .map(([label, score]) => ({ label, score }))
    .filter((item) => Number.isFinite(item.score) && item.score > 0)
    .sort((a, b) => b.score - a.score);
  if (sorted.length === 0) return null;
  if (sorted[0].score < minScore) return null;
  if (sorted.length > 1 && sorted[0].score - sorted[1].score < topGap) return null;
  return sorted[0].label;
}

/**
 * 7 类细标签判定：声学基线定高/低/接近；文本词表只辅助细分；只返回一个标签。
 */
export function predictFineEmotion(
  input: FineEmotionInput | null | undefined,
  context: FineEmotionContext = {},
): FineEmotionResult {
  const value = input ?? {};
  const family = familyFromInput(value);
  const hasEvidence = hasEvidenceOf(value);

  // 产品口径：声学基线是唯一主标准。
  // 接近基线 / 无基线 → 平静；高/低唤醒家族锁定，文本词表不能跨族。
  if (family === "near" || family === "unknown") {
    return { label: "平静", family, hasEvidence };
  }

  const text = textOf(value.text);
  const prevText = (context.prev ?? []).map(textOf).filter(Boolean).slice(-2).join(" ");
  const cueText = text.replace(NEGATED_CUE_RE, " ");

  const scores: Record<CueKey, number> = {
    hostile: 0,
    fear: 0,
    anxiety: 0,
    joy: 0,
    sad: 0,
    fatigue: 0,
    defensive: 0,
  };
  for (const rule of CUE_RULES) {
    const hits = countMatches(cueText, rule.re);
    if (hits > 0) scores[rule.key] += hits * rule.weight;
  }
  if (NEGATIVE_MOOD_RE.test(text)) {
    scores.sad += 1.0;
  }

  if (prevText) {
    if (CONTEXT_CONCERN_RE.test(prevText) && scores.defensive > 0) scores.anxiety += 0.8;
    if (CONTEXT_CONFLICT_RE.test(prevText) && scores.hostile > 0) scores.hostile += 0.6;
    if (CONTEXT_SAD_RE.test(prevText) && scores.defensive > 0) scores.sad += 0.35;
  }

  // 转述/影视/玩笑：词表辅助分清零；只按声学基线的默认标签走。
  const reported = REPORTED_OR_FICTION_RE.test(text);
  const t = reported
    ? { hostile: 0, fear: 0, anxiety: 0, joy: 0, sad: 0, fatigue: 0, defensive: 0 }
    : scores;

  // 家族边界仍由基线定：高唤醒/低唤醒/接近/无基线。
  // 高唤醒不再默认“愤怒”，默认“紧张/焦虑”；只有明确敌意/威胁才转愤怒；
  // 明确悲伤（含高唤醒下的哭泣/激动式悲伤）优先悲伤；恐惧/喜悦同理。
  if (family === "high") {
    let bestLabel: FineEmotionLabel = "紧张/焦虑";
    let bestScore = 0.4 + (t.anxiety + t.defensive) * 1.2;
    const options: ReadonlyArray<readonly [FineEmotionLabel, number, number]> = [
      ["悲伤/低落", t.sad * 2.0, 0.9],
      ["愤怒/敌对", t.hostile * 1.4, 1.0],
      ["恐惧", t.fear * 2.0, 1.0],
      ["喜悦/兴奋", t.joy * 2.0, 1.0],
    ];
    for (const [label, score, min] of options) {
      if (score >= min && score > bestScore + 1e-9) {
        bestLabel = label;
        bestScore = score;
      }
    }
    return { label: bestLabel, family, hasEvidence };
  }

  // 低唤醒：默认悲伤/低落；只有明确疲惫词更强时才走疲惫/麻木。
  let lowLabel: FineEmotionLabel = "悲伤/低落";
  const sadScore = 0.5 + t.sad * 2.0;
  if (t.fatigue * 1.8 > sadScore + 1e-9) {
    lowLabel = "疲惫/麻木";
  }
  return { label: lowLabel, family, hasEvidence };
}

/** 仅取标签的便捷函数。 */
export function fineEmotionLabel(
  input: FineEmotionInput | null | undefined,
  context: FineEmotionContext = {},
): FineEmotionLabel {
  return predictFineEmotion(input, context).label;
}

/** 是否允许在 8502 上显示（有历史声学记录才显示；无记录且服务关闭时不显示）。 */
export function hasFineEmotionEvidence(input: FineEmotionInput | null | undefined): boolean {
  return hasEvidenceOf(input ?? {});
}
