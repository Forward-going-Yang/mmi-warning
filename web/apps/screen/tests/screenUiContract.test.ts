/**
 * 8502 前端合同静态检查（极简改造 §3 + 复核页 §5，2026-12-21）：
 * 在没有浏览器的情况下锁定关键 DOM 契约/删除项/接线；真实页面交互由 QA 在 8502 验收。
 * 运行：node --test web/apps/screen/tests/screenUiContract.test.ts
 */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const src = (name: string): string => readFileSync(new URL("../src/" + name, import.meta.url), "utf8");

/** 去掉注释/行注释后再查“不得包含”的文案（注释里说明“已删除某旧功能”不算界面文案）。 */
const codeOnly = (text: string): string =>
  text.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");

const app = src("App.tsx");
const triage = src("components/TriageBoard.tsx");
const simpleCard = src("components/SimpleClueCard.tsx");
const stream = src("components/MessageStream.tsx");
const history = src("components/HistoryPanel.tsx");
const reviewPanel = src("components/ReviewPanel.tsx");
const reviewLib = src("lib/review.ts");
const css = src("styles/v2.css");
const messagesHook = src("hooks/useScreenMessages.ts");

const appCode = codeOnly(app);
const triageCode = codeOnly(triage);
const simpleCardCode = codeOnly(simpleCard);
const streamCode = codeOnly(stream);
const historyCode = codeOnly(history);
const reviewPanelCode = codeOnly(reviewPanel);

/* ============================== 既有 8502 极简改造合同 ============================== */

test("App：聚焦状态/隐藏 TriageBoard/is-clue-focus；不再渲染 ExplainDrawer/SceneBar；保留全屏/清理/历史入口", () => {
  assert.match(app, /focusedClueId/);
  assert.match(app, /is-clue-focus/);
  assert.match(app, /focusedClueId \? null : \(/, "聚焦时不得渲染 TriageBoard");
  assert.match(app, /focusedClue=\{focusedClue\}/);
  assert.match(app, /onExitFocus=\{exitFocus\}/);
  assert.equal(appCode.includes("ExplainDrawer"), false, "主屏不再渲染 ExplainDrawer");
  assert.equal(appCode.includes("SceneBar"), false, "主屏不再渲染 SceneBar");
  assert.equal(appCode.includes("useClueRelated"), false, "主屏不再挂载关联消息抽屉数据源");
  assert.match(app, /Escape/);
  assert.match(app, /setHistoryOpen\(true\)/);
  assert.match(app, /fullscreenPanel/);
});

test("TriageBoard：只留两行筛选（等级单选 + 状态）；无风险方向/仅新线索；使用 SimpleClueCard", () => {
  assert.match(triage, /data-testid="triage-filter-level"/);
  assert.match(triage, /data-testid="triage-filter-status"/);
  assert.match(triage, /data-level=/);
  assert.match(triage, /data-status=/);
  assert.equal((triage.match(/className="v2-filter-row"/g) ?? []).length, 2, "筛选只允许两行");
  assert.equal(triageCode.includes("仅新线索"), false);
  assert.equal(triageCode.includes("RISK_FILTER_OPTIONS"), false);
  assert.equal(triageCode.includes("v2-risk-row"), false);
  assert.equal(triageCode.includes("riskCounts"), false);
  assert.match(triage, /import \{ SimpleClueCard \} from "\.\/SimpleClueCard"/);
  assert.match(triage, /selectLevelFilter\(filters, tab\.level\)/);
  assert.equal(triageCode.includes("ClueCard"), true); // 只是 SimpleClueCard 子串
  assert.equal(/import \{ ClueCard \}/.test(triageCode), false, "三堂研判不再使用旧 ClueCard");
  assert.match(triage, /key: "all", label: "全部"/);
  assert.match(triage, /key: "pending", label: "待复核"/);
  assert.match(triage, /key: "reviewed", label: "已复核"/);
  // 2026-12-21：onReview 改为打开复核页（不再传 reviewed/closed 直接 POST）。
  assert.match(triage, /onReview: \(clueId: string\) => void/);
});

test("SimpleClueCard：仅极简字段 + clue-card/clue-review-btn；不复核 POST；保留旧字段约束", () => {
  assert.match(simpleCard, /data-testid="clue-card"/);
  assert.match(simpleCard, /data-testid="clue-review-btn"/);
  assert.match(simpleCard, /data-clue-id=\{clue\.clue_id\}/);
  assert.match(simpleCard, /simpleClueView\(clue, explain\)/);
  assert.match(simpleCard, /is-selected/);
  assert.match(simpleCard, /onSelect\(clue\.clue_id\)/);
  // 2026-12-21 复核页入口：按钮只打开复核页并选中该线索，不再直接 POST。
  assert.match(simpleCard, /onReview: \(clueId: string\) => void/);
  assert.match(simpleCard, /onReview\(clue\.clue_id\)/);
  assert.equal(simpleCardCode.includes("onReview(clue.clue_id, "), false, "不再带 reviewed/closed 直接提交");
  assert.equal(/apiPost|\/review|runReview|复核中/.test(simpleCardCode), false, "线索卡不再直接 POST 复核");
  assert.match(simpleCard, /title="打开复核页复核该线索"/);
  assert.match(simpleCard, /event\.stopPropagation\(\)/);
  assert.match(simpleCard, /v2-simple-quote/);
  assert.match(simpleCard, /v2-simple-risk/);
  for (const forbidden of ["AI 主判", "置信", "耗时", "模型", "合并", "证据", "时间线", "场景", "v2-ai", "v2-merged", "v2-evidence", "v2-card-risk"]) {
    assert.equal(simpleCardCode.includes(forbidden), false, "SimpleClueCard 不得包含：" + forbidden);
  }
});

test("MessageStream：focusedClue/onExitFocus + focus-banner/focus-exit/msg-audio/board-record-btn + 单 Audio", () => {
  assert.match(stream, /focusedClue: FocusedClue \| null/);
  assert.match(stream, /onExitFocus: \(\) => void/);
  assert.match(stream, /data-testid="focus-banner"/);
  assert.match(stream, /data-testid="focus-exit"/);
  assert.match(stream, /data-testid="msg-audio"/);
  assert.match(stream, /data-testid="board-record-btn"/);
  assert.match(stream, /new SingleAudioPlayer/);
  assert.match(stream, /message\.audio_available === true \?/);
  assert.match(stream, /messageAudioUrl\(message\.message_id\)/);
  assert.match(stream, /describeMessageAudioError/);
  assert.match(stream, /inmateId \? \(/, "板子按钮仅 inmateId 非空时才渲染");
  assert.match(stream, /recordingView\.status === "disabled" \? "离线"/);
  assert.match(stream, /onMessageClick\(clueId\)/);
  assert.match(stream, /focusedClue === null/, "聚焦态点消息正文不切换 focus（避免合并卡跳旧线索）");
  assert.equal(streamCode.includes("消息不显示等级"), false, "删除“消息不显示等级…”提示");
  assert.equal(streamCode.includes("recordingView.hint"), false, "板子按钮不展示 technical error 长文案");
  assert.equal(streamCode.includes("v2-stream-hint"), false);
  assert.match(stream, /返回全部/);
  assert.match(stream, /focusBannerText\(focusedClue\.label\)/);
  assert.match(stream, /v2-focus-banner/);
  assert.match(stream, /v2-msg-audio-err/);
  assert.equal(streamCode.includes("ExplainDrawer"), false);
  assert.match(stream, /new Audio\(\)/, "懒创建单 Audio 实例（便于 QA 注入的 Audio 包装捕获）");
  assert.match(stream, /audioHostRef\.current\?\.appendChild\(audio\)/);
  assert.match(stream, /<div ref=\{audioHostRef\} hidden/);
});

test("MessageStream 复核入口：msg-review-btn（仅 review_kind 非空）+ open-review-btn；stopPropagation 不聚焦", () => {
  assert.match(stream, /import \{ messageReviewTarget, type ReviewKind \} from "\.\.\/lib\/review"/);
  assert.match(stream, /onMessageReview\?: \(kind: ReviewKind, id: string\) => void/);
  assert.match(stream, /onOpenReview\?: \(\) => void/);
  assert.match(stream, /const reviewTarget = messageReviewTarget\(message\)/);
  assert.match(stream, /data-testid="msg-review-btn"/);
  assert.match(stream, /data-review-kind=\{reviewTarget\.kind\}/);
  assert.match(stream, /data-review-id=\{reviewTarget\.id\}/);
  // 按钮在情绪徽标旁（DeviationBadge 之后、声学 chip 之前）。
  const tagsBlock = stream.slice(stream.indexOf("v2-msg-tags"), stream.indexOf("v2-msg-audio"));
  assert.match(tagsBlock, /<DeviationBadge deviation=\{deviation\} size="sm" \/>/);
  assert.ok(
    tagsBlock.indexOf("data-testid=\"msg-review-btn\"") > tagsBlock.indexOf("<DeviationBadge"),
    "复核按钮必须在情绪徽标之后",
  );
  assert.match(stream, /onMessageReview\?\.\(reviewTarget\.kind, reviewTarget\.id\)/);
  // 点击只 stopPropagation + 打开复核页；不得走 onMessageClick（不聚焦）。
  const reviewBlock = stream.slice(
    stream.indexOf("data-testid=\"msg-review-btn\""),
    stream.indexOf("data-testid=\"msg-review-btn\"") + 900,
  );
  assert.match(reviewBlock, /event\.stopPropagation\(\)/);
  assert.match(reviewBlock, /onKeyDown=\{\(event\) => event\.stopPropagation\(\)\}/);
  assert.equal(reviewBlock.includes("onMessageClick"), false, "消息复核按钮不得触发聚焦");
  assert.equal(reviewBlock.includes("onSelect"), false);
  // 顶部总入口：标题栏 actions 里。
  const actionsBlock = stream.slice(stream.indexOf("v2-stream-actions"), stream.indexOf("v2-stream-body"));
  assert.match(actionsBlock, /data-testid="open-review-btn"/);
  assert.match(actionsBlock, /onClick=\{onOpenReview\}/);
  assert.match(stream, /onOpenReview\?: \(\) => void/);
});

test("HistoryPanel：展开线索详情“回听音频”，仅 audioAvailable 显示，走 /api/clues/{id}/audio；其余三 tab/导出保留", () => {
  assert.match(history, /回听音频/);
  assert.match(history, /row\.audioAvailable \?/);
  assert.match(history, /audioUrl\(row\.clueId\)/);
  assert.match(history, /data-testid="hist-audio"/);
  assert.match(history, /describeAudioPlaybackError/);
  assert.match(history, /new SingleAudioPlayer/);
  assert.match(history, /HISTORY_TABS/);
  assert.match(history, /导出 CSV/);
  assert.match(history, /parseHistoryRules/);
  assert.match(history, /AI 判级/);
  assert.match(history, /AI 批注/);
  assert.match(history, /new Audio\(\)/);
  assert.match(history, /audioHostRef\.current\?\.appendChild\(audio\)/);
  assert.match(history, /<div ref=\{audioHostRef\} hidden/);
});

test("useScreenMessages：聚焦查询带 clueId（limit=100）、不合并实时、不翻页；首屏用 layout effect 防闪现；refresh", () => {
  assert.match(messagesHook, /query\.clueId/);
  assert.match(messagesHook, /buildScreenMessagesPath\(/);
  assert.match(messagesHook, /focused \? FOCUS_MESSAGES_LIMIT : FIRST_PAGE_LIMIT/);
  assert.match(messagesHook, /parseScreenMessagesPage\(raw, \{ focused \}\)/);
  assert.match(messagesHook, /focused: Boolean\(clueId\)/);
  assert.match(messagesHook, /if \(clueId \|\| loading \|\| loadingMore \|\| !data\.hasMore\) return;/);
  assert.match(messagesHook, /useLayoutEffect\(\(\) => \{/);
  assert.match(messagesHook, /dispatch\(\{ type: "reset" \}\)/);
  // 2026-12-21：复核提交后重拉首屏（scope 不变也重新请求）。
  assert.match(messagesHook, /refresh: \(\) => void/);
  assert.match(messagesHook, /const \[reloadSeq, setReloadSeq\] = useState\(0\)/);
  assert.match(messagesHook, /\[scopeKey, areaId, cellId, inmateId, levels, clueId, reloadSeq\]/);
  assert.match(messagesHook, /setReloadSeq\(\(value\) => value \+ 1\)/);
  assert.match(messagesHook, /refresh,/);
});

/* ============================== 2026-12-21 复核页（合同 §5） ============================== */

test("App 复核接线：review 状态（seed）、渲染 ReviewPanel、onChanged 刷新线索/消息/快照、ESC 让给 ReviewPanel", () => {
  assert.match(app, /import \{ ReviewPanel \} from "\.\/components\/ReviewPanel"/);
  assert.match(app, /useState<\{ seed: ReviewSeed \| null \} \| null>\(null\)/);
  assert.match(app, /const reviewOpen = review !== null/);
  assert.match(app, /const \[review, setReview\]/);
  assert.match(app, /setReview\(\{ seed: \{ kind: "clue", id: clueId \} \}\)/);
  assert.match(app, /setReview\(\{ seed: \{ kind, id \} \}\)/);
  assert.match(app, /setReview\(\{ seed: null \}\)/);
  assert.match(app, /const closeReview = useCallback\(\(\) => setReview\(null\), \[\]\)/);
  assert.match(app, /if \(reviewOpen \|\| historyOpen\) return;/);
  assert.match(app, /\[fullscreenPanel, focusedClueId, exitFocus, historyOpen, reviewOpen\]/);
  // 入口接线：线索卡 / 消息 / 顶部。
  assert.match(app, /onReview=\{openClueReview\}/);
  assert.match(app, /onMessageReview=\{openMessageReview\}/);
  assert.match(app, /onOpenReview=\{openReviewList\}/);
  // 渲染：全屏覆盖层，seed + 左树 + 关闭 + onChanged。
  assert.match(app, /\{review \? \(/);
  assert.match(app, /<ReviewPanel/);
  assert.match(app, /seed=\{review\.seed\}/);
  assert.match(app, /tree=\{treeFeed\.tree\}/);
  assert.match(app, /onClose=\{closeReview\}/);
  assert.match(app, /onChanged=\{handleReviewChanged\}/);
  // onChanged：刷新线索 + 消息 + state（KPI/实时消息）。
  assert.match(app, /const refreshClues = clueFeed\.refresh/);
  assert.match(app, /const \{ state, error, online, refresh: refreshState \} = useScreenFeed\(feedQuery\)/);
  assert.match(app, /refreshClues\(\)/);
  assert.match(app, /screenMessages\.refresh\(\)/);
  assert.match(app, /refreshState\(\)/);
  // 不改变既有行为：主屏状态/聚焦/全屏/清理/历史仍在；不再由 App 直接 POST 复核。
  assert.equal(appCode.includes("clueFeed.review"), false, "App 不再直接调用旧 POST 复核");
  assert.match(app, /handleFiltersChange/);
  assert.match(app, /setFullscreenPanel/);
  assert.match(app, /<MessageStream/);
  assert.match(app, /<HistoryPanel/);
  assert.match(app, /<Toast/);
});

test("ReviewPanel：全屏覆盖层（头部/返回/筛选/列表/详情/步骤/音频/结论）与全部 data-testid", () => {
  // 头部。
  assert.match(reviewPanel, /role="dialog"/);
  assert.match(reviewPanel, /aria-label="复核"/);
  assert.match(reviewPanel, /<h2>复核<\/h2>/);
  assert.match(reviewPanel, /值班民警 · 证据 → 判断 → 结论/);
  assert.match(reviewPanel, /data-testid="review-close"/);
  assert.match(reviewPanel, /← 返回大屏/);
  // 筛选：状态/类型/标签/时间/监室/犯人/重置。
  assert.match(reviewPanel, /data-testid="review-filters"/);
  assert.match(reviewPanel, /data-testid="review-filter-status"/);
  assert.match(reviewPanel, /data-status=\{option\.value\}/);
  assert.match(reviewPanel, /data-testid="review-filter-kind"/);
  assert.match(reviewPanel, /data-kind=\{option\.value\}/);
  assert.match(reviewPanel, /data-testid="review-filter-tag"/);
  assert.match(reviewPanel, /data-tag=\{option\.value\}/);
  assert.match(reviewPanel, /data-testid="review-filter-from"/);
  assert.match(reviewPanel, /data-testid="review-filter-to"/);
  assert.match(reviewPanel, /data-testid="review-filter-cell"/);
  assert.match(reviewPanel, /data-testid="review-filter-inmate"/);
  assert.match(reviewPanel, /data-testid="review-reset"/);
  assert.match(reviewPanel, /REVIEW_STATUS_FILTER_OPTIONS\.map/);
  assert.match(reviewPanel, /REVIEW_KIND_FILTER_OPTIONS\.map/);
  assert.match(reviewPanel, /REVIEW_TAG_FILTER_OPTIONS\.map/);
  // 任一筛选变化即请求：首屏 effect 依赖全部筛选字段 + listVersion，重置强制重拉。
  assert.match(reviewPanel, /buildReviewsPath\(current, 0\)/);
  assert.match(reviewPanel, /\[\s*filters\.status,[\s\S]*?filters\.kind,[\s\S]*?filters\.tag,[\s\S]*?filters\.fromMs,[\s\S]*?filters\.toMs,[\s\S]*?filters\.cellId,[\s\S]*?filters\.inmateId,[\s\S]*?listVersion,\s*\]/);
  assert.match(reviewPanel, /parseReviewDateInput\(value, which === "to"\)/);
  assert.match(reviewPanel, /setFilters\(createDefaultReviewFilters\(\)\)/);
  assert.match(reviewPanel, /reviewCellOptions\(tree\)/);
  assert.match(reviewPanel, /reviewInmateOptions\(tree, filters\.cellId\)/);
  // 左列表：review-list/review-item（data-kind/id/status）/review-more。
  assert.match(reviewPanel, /data-testid="review-list"/);
  assert.match(reviewPanel, /data-testid="review-item"/);
  assert.match(reviewPanel, /data-kind=\{item\.kind\}/);
  assert.match(reviewPanel, /data-id=\{item\.id\}/);
  assert.match(reviewPanel, /data-status=\{item\.status\}/);
  assert.match(reviewPanel, /formatReviewClock\(item\.ts\)/);
  assert.match(reviewPanel, /reviewItemWho\(item\)/);
  assert.match(reviewPanel, /reviewItemText\(item\)/);
  assert.match(reviewPanel, /data-testid="review-more"/);
  assert.match(reviewPanel, /items\.length < total/);
  assert.match(reviewPanel, /buildReviewsPath\(filters, items\.length\)/);
  assert.match(reviewPanel, /mergeReviewItems\(previous, data\.items\)/);
  assert.match(reviewPanel, /setSelected\(\{ kind: item\.kind, id: item\.id \}\)/);
  // 右详情：review-detail（data-kind/id）+ 头部 + 状态徽标 + 步骤条。
  assert.match(reviewPanel, /data-testid="review-detail"/);
  assert.match(reviewPanel, /data-kind=\{detailKind \?\? ""\}/);
  assert.match(reviewPanel, /data-id=\{detailId\}/);
  assert.match(reviewPanel, /data-testid="review-detail-title"/);
  assert.match(reviewPanel, /reviewDetailTitle\(detail\)/);
  assert.match(reviewPanel, /data-testid="review-status-badge"/);
  assert.match(reviewPanel, /data-status=\{detail\.review\.status\}/);
  assert.match(reviewPanel, /data-testid="review-steps"/);
  assert.match(reviewPanel, /data-section="evidence"/);
  assert.match(reviewPanel, /data-section="judgment"/);
  assert.match(reviewPanel, /data-section="conclusion"/);
  assert.match(reviewPanel, /<h4>证据<\/h4>/);
  assert.match(reviewPanel, /<h4>判断<\/h4>/);
  assert.match(reviewPanel, /<h4>结论<\/h4>/);
  // 证据：原声（真实播放/停止、失败显示错误）、转写、情绪偏离。
  assert.match(reviewPanel, /data-testid="review-audio"/);
  assert.match(reviewPanel, /data-audio-url=\{detail\.audio\.url \?\? ""\}/);
  assert.match(reviewPanel, /data-audio-available=\{detail\.audio\.available \? "1" : "0"\}/);
  assert.match(reviewPanel, /aria-pressed=\{audioPlaying\}/);
  assert.match(reviewPanel, /disabled=\{!detail\.audio\.available \|\| !detail\.audio\.url\}/);
  assert.match(reviewPanel, /"▶ 播放原声"/);
  assert.match(reviewPanel, /"■ 停止播放"/);
  assert.match(reviewPanel, /new SingleAudioPlayer/);
  assert.match(reviewPanel, /new Audio\(\)/);
  assert.match(reviewPanel, /audioHostRef\.current\?\.appendChild\(audio\)/);
  assert.match(reviewPanel, /<div ref=\{audioHostRef\} hidden/);
  assert.match(reviewPanel, /describeAudioError\(url\)/);
  assert.match(reviewPanel, /data-testid="review-audio-error"/);
  assert.match(reviewPanel, /data-audio-error="1"/);
  assert.match(reviewPanel, /播放失败：\{audioError\?\.text\}/);
  assert.match(reviewPanel, /playerRef\.current\?\.toggle\(currentAudioUrl, currentAudioUrl\)/);
  // 切条目停止上一条：effect 依赖 selectedKey/currentAudioUrl 调 stop()；卸载 dispose。
  assert.match(reviewPanel, /playerRef\.current\?\.stop\(\)/);
  assert.match(reviewPanel, /\[selectedKey, currentAudioUrl\]/);
  assert.match(reviewPanel, /playerRef\.current\?\.dispose\(\)/);
  assert.match(reviewPanel, /data-testid="review-transcript"/);
  assert.match(reviewPanel, /detail\.transcript/);
  assert.match(reviewPanel, /data-testid="review-message"/);
  assert.match(reviewPanel, /data-testid="review-emotion"/);
  assert.match(reviewPanel, /reviewEmotionLevelLabel\(detail\.emotion\.level\)/);
  assert.match(reviewPanel, /reviewEmotionDimRows\(detail\.emotion\)/);
  assert.match(reviewPanel, /data-testid="review-emotion-deviation"/);
  assert.match(reviewPanel, /data-testid="review-emotion-label"/);
  assert.match(reviewPanel, /data-testid="review-emotion-level"/);
  assert.match(reviewPanel, /data-dim=\{row\.key\}/);
  assert.match(reviewPanel, /detail\.emotion\.thresholds/);
  assert.match(reviewPanel, /detail\.emotion\.evidence\.map/);
  // 判断：线索（含无关联线索文案）；AI 复核/批注（无 AI 文案）。
  assert.match(reviewPanel, /data-testid="review-clue"/);
  assert.match(reviewPanel, /data-has-clue=\{detail\.clue \? "1" : "0"\}/);
  assert.match(reviewPanel, /data-clue-id=\{detail\.clue\?\.clue_id \?\? ""\}/);
  assert.match(reviewPanel, /reviewClueRiskViews\(detail\.clue\)/);
  assert.match(reviewPanel, /detail\.clue\.reason_standard/);
  assert.match(reviewPanel, /detail\.clue\.evidence_quote/);
  assert.match(reviewPanel, /reviewPushStatusLabel\(detail\.push\?\.status \?\? detail\.clue\.push_status\)/);
  assert.match(reviewPanel, /REVIEW_NO_CLUE_TEXT/);
  assert.match(reviewPanel, /data-testid="review-ai"/);
  assert.match(reviewPanel, /data-testid="review-ai-semantic"/);
  assert.match(reviewPanel, /data-testid="review-ai-committee"/);
  assert.match(reviewPanel, /data-testid="review-ai-annotation"/);
  assert.match(reviewPanel, /reviewAiHasContent\(detail\.ai\) && reviewAiAvailable\(detail\.ai\)/);
  assert.match(reviewPanel, /REVIEW_NO_AI_TEXT/);
  assert.match(reviewPanel, /data-testid="review-no-ai"/);
  assert.match(reviewPanel, /7B 主判/);
  assert.match(reviewPanel, /4B 复核/);
  assert.match(reviewPanel, /AI 批注/);
  assert.match(reviewPanel, /无 7B 主判/);
  assert.match(reviewPanel, /无 4B 复核/);
  assert.match(reviewPanel, /无批注/);
  // 结论：已有记录（reviewer/时间/备注）、三动作单选、备注、提交、成功提示。
  assert.match(reviewPanel, /data-testid="review-record"/);
  assert.match(reviewPanel, /reviewHasRecord\(detail\.review\)/);
  assert.match(reviewPanel, /复核人：\{detail\.review\.reviewer \?\? "—"\}/);
  assert.match(reviewPanel, /时间：\{formatReviewDateTime\(detail\.review\.reviewed_at\)\}/);
  assert.match(reviewPanel, /data-testid="review-record-note"/);
  assert.match(reviewPanel, /REVIEW_DECISION_OPTIONS\.map/);
  assert.match(reviewPanel, /data-testid=\{"review-decision-" \+ option\.decision\}/);
  assert.match(reviewPanel, /data-decision=\{option\.decision\}/);
  assert.match(reviewPanel, /aria-pressed=\{active\}/);
  assert.match(reviewPanel, /data-testid="review-impact"/);
  assert.match(reviewPanel, /reviewImpactSummary\(detail\.kind\)/);
  assert.match(reviewPanel, /reviewActionImpact\(detail\.kind, decision\)/);
  assert.match(reviewPanel, /data-testid="review-note"/);
  assert.match(reviewPanel, /maxLength=\{REVIEW_NOTE_MAX\}/);
  assert.match(reviewPanel, /data-testid="review-submit"/);
  assert.match(reviewPanel, /disabled=\{!decision \|\| submitting\}/);
  assert.match(reviewPanel, /buildReviewSubmitPath\(target\.kind, target\.id\)/);
  assert.match(reviewPanel, /buildReviewSubmitBody\(submittedDecision, note\)/);
  assert.match(reviewPanel, /"item" in record \? record\.item : raw/);
  assert.match(reviewPanel, /normalizeReviewDetail\(rawItem\)/);
  assert.match(reviewPanel, /setSuccess\(reviewSubmitSuccessText\(submittedDecision\)\)/);
  assert.match(reviewPanel, /data-testid="review-success"/);
  assert.match(reviewPanel, /role="status"/);
  assert.match(reviewPanel, /onChanged\?\.\(\)/);
  assert.match(reviewPanel, /refreshList\(\)/);
  assert.match(reviewPanel, /data-testid="review-submit-error"/);
  // 空态/加载/错误/重试。
  assert.match(reviewPanel, /data-testid="review-empty-detail"/);
  assert.match(reviewPanel, /data-testid="review-detail-loading"/);
  assert.match(reviewPanel, /data-testid="review-detail-error"/);
  assert.match(reviewPanel, /data-testid="review-list-loading"/);
  assert.match(reviewPanel, /data-testid="review-list-empty"/);
  assert.match(reviewPanel, /data-testid="review-list-error"/);
  // ESC 由 ReviewPanel 自己关闭（捕获阶段 + 阻止冒泡，避免入口按钮 keydown stopPropagation 或 App 再次处理）。
  assert.match(reviewPanel, /event\.key !== "Escape"/);
  assert.match(reviewPanel, /event\.stopPropagation\(\)/);
  assert.match(reviewPanel, /document\.addEventListener\("keydown", onKeyDown, true\)/, "ESC 用捕获阶段，避免入口按钮 stopPropagation 截断");
  assert.match(reviewPanel, /document\.removeEventListener\("keydown", onKeyDown, true\)/);
  // 不引入旧抽屉/不改历史页。
  assert.equal(reviewPanelCode.includes("ExplainDrawer"), false);
  assert.equal(reviewPanelCode.includes("HistoryPanel"), false);
});

test("lib/review：无 AI/无关联线索固定文案、9 个筛选/动作常量与 API 路径齐全", () => {
  assert.match(reviewLib, /export const REVIEW_NO_AI_TEXT = "无 AI 复核\/批注"/);
  assert.match(reviewLib, /export const REVIEW_NO_CLUE_TEXT = "无关联线索 · 情绪偏离仅作辅助证据，不单独判级"/);
  assert.match(reviewLib, /export const REVIEW_STATUS_LABELS: Record<ReviewStatus, string> = \{/);
  assert.match(reviewLib, /real_risk: "实时风险"/);
  assert.match(reviewLib, /reported: "转述"/);
  assert.match(reviewLib, /fiction: "影视虚构"/);
  assert.match(reviewLib, /test: "测试"/);
  assert.match(reviewLib, /uncertain: "不确定"/);
  assert.match(reviewLib, /unavailable: "不可用"/);
  assert.match(reviewLib, /return "\/api\/reviews\?" \+ params\.toString\(\)/);
  assert.match(reviewLib, /return "\/api\/reviews\/" \+ kind \+ "\/" \+ encodeURIComponent\(id\)/);
  assert.match(reviewLib, /return buildReviewDetailPath\(kind, id\) \+ "\/review"/);
  assert.match(reviewLib, /确认（维持）/);
  assert.match(reviewLib, /误报（关闭\/不计）/);
  assert.match(reviewLib, /待复查/);
  assert.match(reviewLib, /维持并签收推送/);
  assert.match(reviewLib, /关闭并降 L3 留档/);
  assert.match(reviewLib, /移出统计/);
  assert.match(reviewLib, /保持待复核/);
});

test("CSS：复核覆盖层固定全屏、两栏 360/340、详情自适应、不横向溢出、消息复核按钮/动作/播放态/成功态", () => {
  assert.match(css, /\.v2-app \.v2-review \{\s*position: fixed;\s*inset: 0;\s*z-index: 95;/);
  assert.match(css, /\.v2-app \.v2-review-body \{\s*flex: 1;\s*min-height: 0;\s*display: grid;\s*grid-template-columns: 360px minmax\(0, 1fr\);/);
  assert.match(css, /@media \(max-width: 1440px\) \{[\s\S]*?\.v2-app \.v2-review-body \{ grid-template-columns: 340px minmax\(0, 1fr\); \}/);
  assert.match(css, /\.v2-app \.v2-review-detail-panel \{[\s\S]*?overflow-y: auto;[\s\S]*?overflow-x: hidden;/);
  assert.match(css, /\.v2-app \.v2-review-list \{[\s\S]*?overflow-y: auto;[\s\S]*?overflow-x: hidden;/);
  assert.match(css, /\.v2-app \.v2-review \{[\s\S]*?overflow: hidden;/);
  assert.match(css, /\.v2-app \.v2-msg-review \{/);
  assert.match(css, /\.v2-app \.v2-review-entry \{/);
  assert.match(css, /\.v2-app \.v2-review-audio\.is-playing \{/);
  assert.match(css, /\.v2-app \.v2-review-decision\.is-on \{/);
  assert.match(css, /\.v2-app \.v2-review-decision--false_positive\.is-on \{/);
  assert.match(css, /\.v2-app \.v2-review-success \{/);
  assert.match(css, /\.v2-app \.v2-review-noclue \{/);
  assert.match(css, /\.v2-app \.v2-review-noai \{/);
  // 列表 340–380px：360/340 都在区间内；详情 minmax(0,1fr) 自适应。
  const widths = [...css.matchAll(/\.v2-app \.v2-review-body \{[^}]*grid-template-columns: (\d+)px/g)].map((m) => Number(m[1]));
  assert.ok(widths.length >= 2, "应有默认 + 1366 两档列表宽度");
  for (const width of widths) {
    assert.ok(width >= 340 && width <= 380, "列表宽度须在 340–380px：" + width);
  }
});

/* ============================== 既有 8502 CSS 合同 ============================== */

test("CSS：聚焦全宽、极简卡、喇叭、两行筛选、KPI 缩小、历史回听样式齐备", () => {
  assert.match(css, /\.v2-app\.is-clue-focus:not\(\.is-panel-fullscreen\) \.v2-main \{\s*grid-template-columns: 260px minmax\(0, 1fr\);/);
  assert.match(css, /\.v2-app\.is-clue-focus:not\(\.is-panel-fullscreen\) \.v2-main\.is-tree-collapsed/);
  assert.match(css, /\.v2-app \.v2-simple-card \{/);
  assert.match(css, /\.v2-app \.v2-simple-quote \{/);
  assert.match(css, /\.v2-app \.v2-simple-risk \{/);
  assert.match(css, /\.v2-app \.v2-msg-audio \{/);
  assert.match(css, /\.v2-app \.v2-msg-audio\.is-playing \{/);
  assert.match(css, /\.v2-app \.v2-focus-banner \{/);
  assert.match(css, /\.v2-app \.v2-focus-exit \{/);
  assert.match(css, /\.v2-app \.v2-hist-audio \{/);
  assert.match(css, /\.v2-app \.kpi-value \{\s*font-size: 24px;/);
  assert.match(css, /\.v2-app \.header \{\s*flex: 0 0 56px;/);
});

/* ============================== 2026-12-22 复核页改版合同：一眼看懂 + 默认折叠 + 吸底/两栏 + 语义色 ============================== */

test("2026-12-22 复核页改版合同：一眼看懂 + 默认折叠 + 吸底/两栏 + 语义色", () => {
  const reviewCode = reviewPanelCode;
  const reviewLibCode = codeOnly(reviewLib);

  /* 1) 新增 testid：说明条、高级筛选、机器意见/上下文/原始数值/完整影响折叠、备注、下一条 */
  const newTestIds = [
    "review-guide",
    "review-guide-toggle",
    "review-guide-open",
    "review-more-filters",
    "review-advanced-filters",
    "review-ai-toggle",
    "review-ai-failed-note",
    "review-context-toggle",
    "review-emotion-raw-toggle",
    "review-emotion-raw",
    "review-impact-toggle",
    "review-impact-detail",
    "review-note-toggle",
    "review-next",
  ];
  for (const id of newTestIds) {
    assert.match(reviewCode, new RegExp('data-testid="' + id + '"'), "改版 testid 缺失：" + id);
  }

  /* 2) 顶部说明条：这是什么 / 有什么用 / 怎么用；默认展开、可收起、可再打开 */
  assert.match(reviewCode, /aria-label="页面说明"/);
  assert.match(reviewCode, /data-testid="review-guide"/);
  for (const text of [
    "值班复核台：系统筛出线索（L1 立即处置 / L2 需关注）与情绪偏离，由人复核；L3 仅留档",
    "确认=认可系统判断（保留）· 误报=关闭/不计入统计 · 待复查=稍后再看（进入「待复查」）；影响等级/推送/统计并留痕",
    "这是什么",
    "有什么用",
    "怎么用",
    "听原声",
    "看证据",
    "选结论并提交",
    "查看页面说明",
  ]) {
    assert.ok(reviewCode.includes(text), "说明条文案缺失：" + text);
  }
  assert.match(reviewCode, /setShowGuide\(false\)/);
  assert.match(reviewCode, /setShowGuide\(true\)/);

  /* 3) 空态：三步（听原声/看证据/选结论）+ 颜色图例（文字随颜色出现，不靠颜色单独表达） */
  assert.match(reviewCode, /data-testid="review-empty-detail"/);
  assert.match(reviewCode, /从左侧选一条开始复核/);
  assert.match(reviewCode, /v2-review-empty-steps/);
  assert.match(
    reviewCode,
    /v2-review-empty-steps[\s\S]*?<b>听原声<\/b>[\s\S]*?<b>看证据<\/b>[\s\S]*?<b>选结论<\/b>/,
  );
  assert.match(reviewCode, /v2-review-legend/);
  assert.match(
    reviewCode,
    /v2-review-legend[\s\S]*?L1 立即处置[\s\S]*?L2 需关注[\s\S]*?情绪偏离（仅辅助证据）[\s\S]*?L3 仅留档/,
  );

  /* 4) 默认折叠状态：说明条默认开，其余折叠项默认 false */
  assert.match(reviewCode, /const \[showGuide, setShowGuide\] = useState\(true\);/);
  for (const flag of [
    "showAdvancedFilters",
    "showMachineDetail",
    "showEmotionRaw",
    "showContextMessages",
    "showImpactDetail",
    "showNote",
  ]) {
    const setter = "set" + flag.charAt(0).toUpperCase() + flag.slice(1);
    assert.match(
      reviewCode,
      new RegExp("const \\[" + flag + ", " + setter + "\\] = useState\\(false\\);"),
      "折叠状态默认值应为 false：" + flag,
    );
  }

  /* 5) 折叠条件表达式 + aria-expanded：高级筛选/AI 原始理由/上下文/情绪原始数值/完整影响/备注 */
  assert.match(
    reviewCode,
    /showAdvancedFilters \? \(\s*<div className="v2-review-advanced" data-testid="review-advanced-filters">/,
  );
  assert.match(reviewCode, /showMachineDetail \? \(\s*<div className="v2-review-ai-grid">/);
  assert.match(
    reviewCode,
    /showEmotionRaw \? \(\s*<div className="v2-review-emotion-raw" data-testid="review-emotion-raw">/,
  );
  assert.match(
    reviewCode,
    /showImpactDetail \? \(\s*<div className="v2-review-impact-detail" data-testid="review-impact-detail">/,
  );
  assert.match(reviewCode, /showNote \? \(\s*<div className="v2-review-note-row">/);
  assert.match(reviewCode, /detail\.messages\.length <= 2 \|\| showContextMessages/);
  assert.match(reviewCode, /showContextMessages\s*\?\s*"收起上下文消息（"/);
  assert.match(reviewCode, /"展开上下文消息（"/);
  for (const flag of [
    "showAdvancedFilters",
    "showMachineDetail",
    "showContextMessages",
    "showEmotionRaw",
    "showImpactDetail",
    "showNote",
  ]) {
    assert.match(
      reviewCode,
      new RegExp("aria-expanded=\\{" + flag + "\\}"),
      "折叠按钮缺少 aria-expanded：" + flag,
    );
  }

  /* 6) 机器意见：摘要 pills + 一行话 + 展开按钮；原始三块折叠；新文案在 helper 中 */
  assert.match(reviewCode, /reviewMachineSummary\(detail\?\.ai\)/);
  assert.match(reviewCode, /machineSummary\.pills\.map/);
  assert.match(reviewCode, /data-ai-pill=\{pill\.key\}/);
  assert.match(reviewCode, /machineSummary\.text/);
  assert.match(reviewCode, /机器意见/);
  assert.match(reviewLibCode, /export function reviewMachineSummary\(/);
  for (const text of [
    "机器初判（7B）",
    "机器复核（4B）",
    "机器批注（AI）",
    "机器初判与复核一致：",
    "机器初判与复核结论不同，请以原声和证据为准",
    "机器意见不完整，仅供参考",
  ]) {
    assert.ok(reviewLibCode.includes(text), "机器意见摘要文案缺失：" + text);
  }

  /* 7) 短后果（三动作副文案）与折叠完整影响：helper 调用 + 旧 reviewActionImpact/reviewImpactSummary */
  assert.match(reviewLibCode, /export function reviewActionShortImpact\(/);
  assert.match(reviewCode, /reviewActionShortImpact\(detail\.kind, option\.decision, \{/);
  assert.match(reviewCode, /reviewActionShortImpact\(detail\.kind, decision, \{/);
  assert.match(reviewCode, /pushStatus: activePushStatus/);
  assert.match(reviewCode, /linkedClue/);
  for (const text of ["动作影响", "先选结论；选中后显示具体后果，点「提交复核」才生效。", "三种结论分别会怎样？", "完整影响"]) {
    assert.ok(reviewCode.includes(text), "动作影响文案缺失：" + text);
  }
  assert.match(
    reviewCode,
    /data-testid="review-impact-detail"[\s\S]*?reviewActionImpact\(detail\.kind, decision\)/,
  );
  assert.match(reviewCode, /reviewImpactSummary\(detail\.kind\)/);

  /* 8) 备注折叠 + 下一条待复核：不自动跳，点 review-next 才切；成功后保留 next 入口 */
  assert.match(reviewCode, /data-testid="review-note-toggle"/);
  assert.match(reviewCode, /aria-expanded=\{showNote\}/);
  for (const text of ["＋ 添加备注（可选）", "修改备注", "收起备注"]) {
    assert.ok(reviewCode.includes(text), "备注折叠文案缺失：" + text);
  }
  assert.match(reviewCode, /data-testid="review-note"[\s\S]*?maxLength=\{REVIEW_NOTE_MAX\}/);
  assert.match(reviewCode, /setShowNote\(false\)/);
  assert.match(reviewCode, /setNextTarget\(nextSeed\)/);
  assert.match(reviewCode, /const goNext = useCallback/);
  assert.match(reviewCode, /data-testid="review-success"[\s\S]*?data-testid="review-next"/);
  assert.match(reviewCode, /下一条待复核 →/);
  assert.match(reviewCode, /onClick=\{goNext\}/);
  assert.match(reviewCode, /setSelected\(\{ kind: nextTarget\.kind, id: nextTarget\.id \}\)/);

  /* 9) CSS：结论吸底 + 宽屏两栏 + ≤1440 单栏 + 语义 token / hero tone 映射 */
  assert.match(css, /\.v2-app \.v2-review-conclusion \{\s*position: sticky;\s*bottom: 0;/);
  assert.match(
    css,
    /\.v2-app \.v2-review-columns \{\s*display: grid;\s*grid-template-columns: minmax\(0, 1\.06fr\) minmax\(0, 0\.94fr\);/,
  );
  const media1440 = css.slice(css.lastIndexOf("@media (max-width: 1440px)"), css.lastIndexOf("@media (max-width: 1280px)"));
  assert.match(
    media1440,
    /\.v2-app \.v2-review-columns \{ grid-template-columns: minmax\(0, 1fr\) minmax\(0, 1fr\); gap: 10px; align-items: start; \}/,
    "≤1440（1366）详情应保持证据/判断两栏并排",
  );
  const media1280 = css.slice(css.lastIndexOf("@media (max-width: 1280px)"));
  assert.match(
    media1280,
    /\.v2-app \.v2-review-columns \{ display: flex; flex-direction: column; gap: 8px; align-items: stretch; \}/,
    "≤1280 详情两栏应降为单栏",
  );
  for (const token of [
    "--rv-l1: #ff5d6c;",
    "--rv-l2: #ffb020;",
    "--rv-emo: #b28cff;",
    "--rv-gray: #8fa3bf;",
    "--rv-blue: #4d9fff;",
    "--rv-green: #2fd6a6;",
  ]) {
    assert.ok(css.includes(token), "语义色 token 缺失：" + token);
  }
  for (const [tone, token] of [
    ["l1", "--rv-l1"],
    ["l2", "--rv-l2"],
    ["emotion", "--rv-emo"],
    ["neutral", "--rv-blue"],
  ] as const) {
    assert.match(
      css,
      new RegExp("\\.v2-app \\.v2-review-detail--" + tone + " \\{\\s*--rv-accent: var\\(" + token + "\\);"),
      "hero tone 语义映射缺失：" + tone,
    );
  }
  assert.match(reviewCode, /<div className="v2-review-columns">/);
  assert.match(reviewCode, /v2-review-detail--" \+ heroTone/);
  assert.match(reviewCode, /v2-review-hero--" \+ heroTone/);
  assert.match(reviewCode, /v2-review-hero-tag--" \+ heroTone/);
  assert.match(reviewCode, /const heroTone: "l1" \| "l2" \| "emotion" \| "neutral"/);

  /* 10) 不靠颜色单独表达：图例/hero 文案/状态文字/动作文字 + 装饰图标 aria-hidden */
  assert.match(
    reviewCode,
    /const heroTag = !detail[\s\S]*?"仅辅助证据"[\s\S]*?"立即处置"[\s\S]*?"需关注"[\s\S]*?"仅留档"/,
  );
  assert.match(reviewCode, /data-testid="review-status-badge"[\s\S]*?detail\.review\.status_label/);
  assert.match(reviewCode, /v2-review-decision-icon" aria-hidden="true"/);
  assert.match(reviewCode, /<b>\{option\.label\}<\/b>/);
  for (const text of ["L1 立即处置", "L2 需关注", "情绪偏离（仅辅助证据）", "L3 仅留档"]) {
    assert.ok(reviewCode.includes(text), "语义文字标签缺失（不能只靠颜色表达）：" + text);
  }
});
