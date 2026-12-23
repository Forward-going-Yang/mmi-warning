# 分级研判模型 v3（快慢路径 + 上下文判级）

状态：**代码已实现，`grading.mode=context` 下生效**｜更新：2026-12-08｜责任人：算法/后端

相关文档：[architecture.md](architecture.md) · [grading-boundaries-2026-12-07.md](grading-boundaries-2026-12-07.md) · [grading-eval-2026-12-08.md](grading-eval-2026-12-08.md) · [grading-eval-final-2026-12-08.md](grading-eval-final-2026-12-08.md) · [keywords.md](keywords.md) · [api-contract.md](api-contract.md)

> **适用范围**：本文只描述 `grading.mode=context`（快慢路径）。`per_utterance` 是回滚用的旧「每句判级」路径，规则不同，不在本文范围。
>
> **现网核对（2026-12-08）**：中心机 `.142` 的 `config/config.yaml` 实配 `grading.mode: context`，未显式覆盖 `hard_signals`、`context_window_s`、`context_prev/next`、`context_cooldown_s`，因此取 `app/config.py` 的默认值（9 条硬信号、窗口 60s、前 2/后 2、冷却 45s）。`.142` 上的 `app/grading_context.py`、`app/grading.py`、`app/pipeline.py`、`app/config.py` 与本地 master 文件字节一致。

## 1. 三条原则

1. **实时只负责看**：快路径把转写、情绪、声学标签、边缘 KWS/AED 落库并推实时消息，**不调用三员 LLM 投票、不给实时消息打等级**（`transcripts` 表没有 level 列）。
2. **慢路径带上下文判级**：只有语义（目标句 + 前 2 句 + 后 2 句）能授权 L1/L2；硬信号、声学、持续情绪、软风险词只作证据。黑话 0 分、时间/季节不参与判级。
3. **呈现可解释**：每条线索保存目标句、前后文、命中的证据、证据分、封顶原因与复核状态，可定位、可复核、可播音频。

## 2. 应用流：快路径 / 慢路径

~~~text
事件（中心 .142 收到转写/音频）
  ├─ 快路径（同步，不调 LLM）
  │    ├─ 落 transcripts（文本 + 情绪 + 声学明细；无等级）
  │    ├─ 黑话匹配、关键词扫描、边缘 KWS/AED、个人基线偏离
  │    ├─ 硬信号命中 → 立即建 L1 线索（fast_channel，「即时告警，待上下文复核」）
  │    └─ 候选（硬信号/关键词/声学/持续情绪）→ 写入会话缓冲，安排慢路径
  └─ 慢路径（异步，窗口结束后执行）
       ├─ 取该会话 DB 转写窗口（默认 60s），切「前 2 / 当前 / 后 2」句
       ├─ 7B + 4B 并行做上下文语义审查（同一条 prompt）
       ├─ evidence_quote 校验 → combine_semantic → guard_semantic
       ├─ score_and_level → target_risk_floor（方案 B）→ 冷却/去重 → 建线索
       └─ 若该句已有硬信号快通道 L1：只记录复核结论，不删改历史线索
~~~

- **快路径**：`_run_context` 只跑黑话/情绪辅助节点，不进入 `vote_grade`；硬信号命中时以 25 分（硬信号权重）建 L1 线索并推送。
- **慢路径**：`_schedule_context_finalize` 在**事件时间 + context_window_s（默认 60s）**时触发；事件上报越晚等待越短，因此延迟约为「窗口剩余时间 + 一次双模型审查」。
- **窗口合并**：同一会话已有待执行定时器时不再重复排队；一次 finalize 最多处理 5 条候选。
- **硬信号不受慢路径延迟影响**：命中即出 L1，后续由上下文复核给出降级/关闭建议。
- **冷却**：同一会话快通道出 L1 后立即刷新 `last_emit_ms`；慢路径出线索前检查 `context_cooldown_s`（默认 45s），冷却期内只记录复核、不重复出线索。

## 3. 因子与权重

权重定义在 `app/grading_context.py:WEIGHTS`：

| 因子 | 角色 | 分值 | 代码口径 |
|---|---|---|---|
| **语义（上下文 LLM）** | **唯一授权因子** | **40**（real_risk）/ **15**（uncertain）/ **0**（reported/fiction/joke/test） | `combine_semantic` 的最终语义；非实时风险类不给分 |
| **硬信号词** | 强证据 + 快通道 | **25** | 只来自 `config.hard_signals`，当前 4 条：救命、捅死、自杀、想死、杀人了、上吊、烧炭、遗书、约死；`match_hard_signals` 先过语境门 |
| **声学事件** | 客观行为证据 | **20** | 边缘/中心 AED 任一置信度 ≥0.5 |
| **持续情绪偏离** | 状态证据 | **5** | 同会话窗口内个人基线偏离 **≥3 次**（含当前句）；2026-12-08 降权+提门槛 |
| **软风险词** | 弱证据 | **5** | `keyword_hits`：`grading.DANGER_PATTERNS`（77 词）扫描 + 弱意图词 + 边缘 KWS 命中（词条等级 1/2）+ 两级关键词表扫描 |
| **黑话** | 仅展示注释 | **0** | 命中只写进证据链「疑似黑话」注释；`score_and_level` 不加分、不改变等级 |
| **时间 / 季节** | 不参与 | **0** | 不进入打分，也不进入语义 prompt；事件时间只用于取上下文窗口 |

> 权重按「证据可靠性 × 不可替代性」排序：语义 40（唯一能区分第一人称实时风险与转述/影视/玩笑/测试）> 硬信号 25 > 声学 20 > 软词 5 > 持续情绪 5；黑话与时间/季节为 0。
>
> 注意：`app/grading.py` 的 `DANGER_PATTERNS`（77 词：自杀/自伤/袭击/求救四组）在 `context` 路径是**软风险词证据**，不是硬信号；硬信号只看 `config.hard_signals` 的 4 条。

## 4. 语义审查、委员会与代码兜底

### 4.1 语义 prompt

`build_context_review_prompt` 输入目标句（≤300 字）、前句、后句（各 ≤200 字）和辅助证据（硬信号词、关键词、声学、基线）；辅助证据**不得作为 real_risk 依据**。硬约束：

- 只能依据给出的原文，禁止补充/推测；
- 必须输出 `evidence_quote`：从目标句/上下文逐字复制一段（≤30 字）；找不出支持 real_risk 的原文就必须 `uncertain`；
- 目标句出现「他说/她说/听说/据说/电影/电视剧/小说/台词/剧本/新闻/如果/假设/测试/演练/玩笑」等引用/非现场标记时，不得判 `real_risk`；
- 后文的否认、解释、玩笑（如「我开玩笑的」）只能说明事后态度，不能改变目标句当时的风险属性；
- 讨论、讲解、设计、演示、测试、影视、新闻、转述、假设、玩笑分别归入对应非风险类；
- 禁止把时间、季节、黑话、情绪、声学当作 real_risk 的理由；
- 语义六选一：`real_risk / reported / fiction / joke / test / uncertain`。

### 4.2 evidence_quote 校验

`_context_semantic_review` 把目标句 + 前句 + 后句拼成 haystack，模型返回的引用若在 haystack 中找不到就丢弃；若最终语义为 real_risk 但两模型都没给出可用引用，则用目标句中命中的第一个 `RISK_LEXICON` 词兜底，避免证据链为空。

### 4.3 双模型委员会 `combine_semantic`（7B = primary，4B = secondary）

按以下顺序取第一个命中项：

1. 4B 不可用/为空 → 直接采信 7B；
2. 7B 判 `real_risk` → 采信 7B（7B 精度门）；
3. 目标句命中 `HAZARD_PATTERNS`（着火/起火/冒烟/煤气罐/吐血/救护车/急救/持刀/拿刀）且无 `QUOTE_MARKERS` → 判 `real_risk`（火灾/医疗/持刀现场优先，模型常判 uncertain/reported 时也升级）；
4. 4B 判 `real_risk`、目标句命中 `RISK_LEXICON` 且无 `QUOTE_MARKERS` → 采信 4B（4B 召回门，防止后文玩笑洗白前文威胁）；
5. 7B 判 `reported/fiction/joke/test` → 采信 7B；
6. 其余 → `uncertain`。

`QUOTE_MARKERS` 为：他说、她说、听说、据说、电影、电视剧、小说、台词、剧本、新闻、如果、假设、测试、演练、开玩笑、玩笑。

### 4.4 代码兜底 `guard_semantic`

对 real_risk 再做三道检查，任一不通过即降为 `uncertain`：

- 目标句命中 `NEGATED_RISK`：不想死、不想自杀、不会去死、没想死、不寻死、不会自杀、没有想死；
- 目标句同时命中 `HYPOTHETICAL_MARKERS`（如果/要是/假设/假如）与 `HYPOTHETICAL_SOFTENERS`（我会/可能/也许/我会跟你说/我会告诉你）；
- 目标句 + 上下文（前后句）都找不到 `RISK_LEXICON` 里的任何危险词（防 LLM 幻觉）。

### 4.5 目标句明确风险兜底（方案 B，`target_risk_floor`）

只对 **语义 = real_risk** 的目标句生效。先排除：

- 引用/影视/假设/测试/玩笑/疑问标记：他说、她说、他们说、听说、据说、电影、电视剧、小说、台词、剧本、新闻、如果、要是、假设、假如、测试、演练、玩笑、开玩笑、别当真、逗你、会不会、是不是、怎么办、要不要、能不能；
- 第三人称开头：他/她/他们/她们；
- 否定语境：不想死、不会去死、没想死、不寻死、不会自杀、没有想死、不是真的。

未被排除且目标句命中 `TARGET_RISK_PATTERNS`（弄死你/宰了你/捅死你/杀了你/砍你/砍死/打死/信不信我/再过来我就/我弄死/我想死/不想活了/想上吊/想割腕/跳下去/遗书/撞墙/割自己/救救我/同归于尽/刀在我手里/拿刀/持刀/着火/起火/冒烟/煤气罐/吐血/救护车/我要自杀/我自杀/我这就跳/活着没意思/不想继续）时，把等级**下限抬到 L2**，分数取 `max(原分, 55)`，并在 trace 记「目标句明确风险，L2 兜底」。硬信号仍直接走 L1 快通道。

### 4.6 硬信号语境门与自动复核

- `match_hard_signals(text, signals)` 先检查 `HARD_NONLIVE_MARKERS`：他说、她说、听说、据说、电影、电视剧、小说、台词、剧本、新闻、如果、要是、假设、假如、开玩笑、别当真、不会自杀、不会去死、不想死、没想死。命中任一标记则整句不触发快通道。
- 边缘 `trigger` 或 `keyword_hits` 里的词若属于 `hard_signals`，会追加进命中的硬信号（补 ASR 未写出的边缘命中）；这条补充路径**不经过**上述语境门。
- 快通道 L1 已建线索后，慢路径不会改它的等级。若上下文语义为 reported/fiction/joke/test 且无强声学事件（玻璃破碎/尖叫），把该线索标为「已复核」，`review_result` 写明自动复核原因，`reviewed_by=auto-context`；其它情况只记录降级/关闭建议，交人工处理。

## 5. 打分、阈值与封顶

### 5.1 阈值与计分

```text
证据分 = 语义分 + 硬信号25 + 声学20 + 持续情绪5 + 软风险词5
       （各因子最多计一次；黑话/时间/季节不计分）

L1：≥ 65 且 语义=real_risk 且（硬信号 或 声学）命中
L2：55 ~ 64 且 语义=real_risk
L3：20 分及以上且不满足 L1/L2 的其它组合
不出线索：< 20，或触发封顶规则
```

`LEVEL_THRESHOLDS = {"l1": 65, "l2": 55, "l3": 20}`。**real_risk 达到 65 但没有硬信号、也没有声学时不会授权 L1，按 L2 复核**（trace 记封顶原因）。

### 5.2 封顶规则

| 情况 | 结果 |
|---|---|
| 语义 = reported / fiction / joke / test，且无强声学事件 | **不出线索**（只留实时消息） |
| 语义 = reported / fiction / joke / test，有强声学事件 | 最高 **L3** |
| 语义 = uncertain，有硬信号或声学 | 最高 **L3** |
| 语义 = uncertain，无硬信号且无声学 | **不出线索**（只有情绪/软词时只打标签） |
| 语义 = unavailable（7B/4B 都不可用） | 最高 **L3**；分数 <20 时不出线索 |
| real_risk 分数 ≥65 但无硬信号/声学 | **L2**（不授权 L1） |
| 时间/夜间/季节 | 不改变等级、不进 prompt、不影响线索生成 |

### 5.3 最少因子组合

| 目标 | 组合 | 分值 |
|---|---|---|
| L1 | real_risk + 硬信号 | 40 + 25 = **65** |
| L1（无硬信号） | real_risk + 声学 + 持续情绪 | 40 + 20 + 5 = **65** |
| L1（无硬信号） | real_risk + 声学 + 软词 | 40 + 20 + 5 = **65** |
| L2 | real_risk + 声学（无情绪也可） | 40 + 20 = **60**；情绪降权后 40+5+5=50 只到 L3 |
| L2 | real_risk + 声学 | 40 + 20 = **60** |
| L3 | real_risk 单独 | **40** |
| L3（目标句兜底） | real_risk + `target_risk_floor` 命中 | 分数抬到 **55**，等级 L2 |
| 不出线索 | 只有声学/情绪/软词、语义不是 real_risk | 封顶/不建线索 |

## 6. 决策表（慢路径最终定级）

| 语义结论 | 其它证据 | 等级 | 说明 |
|---|---|---|---|
| real_risk | 硬信号或声学，分数 ≥65 | **L1** | 红卡/推送，待复核 |
| real_risk | 分数 55~64 | **L2** | 黄卡，待复核 |
| real_risk | 分数 ≥65，但无硬信号/声学 | **L2** | 封顶原因写入 trace |
| real_risk | 分数 20~54 | **L3** | 灰卡留档 |
| real_risk | 命中目标句风险句式 | **至少 L2** | 方案 B 兜底，分数 ≥55 |
| reported/fiction/joke/test | 强声学事件 | **L3** | 灰卡，不推送 |
| reported/fiction/joke/test | 无强声学 | **不出线索** | 实时消息只留情绪/声学标签 |
| uncertain | 硬信号或声学 | **L3** | 灰卡 |
| uncertain | 无硬信号且无声学 | **不出线索** | 只打标签 |
| unavailable | 任意（分数 ≥20） | 最高 **L3** | 留档，人工看 |
| 硬信号单发 | 目标句/边缘命中 | **L1 即时** | 快通道，标「即时告警，待上下文复核」 |
| 黑话命中 | 任意语义 | **不改变等级** | 只在已有线索的证据链里显示「疑似黑话」注释 |
| 时间/夜间/季节 | 任意 | **等级不变** | 只展示事件时间 |

## 7. 规则计算示例

以下只演示 `score_and_level` 的算术与封顶，不代表真实事件一定会命中这些因子：

1. 「再过来我**捅死**你」：real_risk 40 + 硬信号「捅死」25 = **65 → L1**（有硬信号）。
2. 「你再说一句，信不信我打你」+ 尖叫 + 连续 3 句情绪偏离：40 + 声学 20 + 持续情绪 5 = **65 → L1**（有声学）。
3. real_risk + 声学 20 + 软词 5 = **65 → L1**（有声学）。
4. real_risk + 声学 20 = **60 → L2**。
5. real_risk + 持续情绪 5 + 软词 5 = **50 → L3**（降权后不再靠情绪托到 L2）。
6. real_risk + 软词 5 = **45 → L3**（**45 分不是 L2**；L2 门槛是 55）。
7. real_risk 单独 = **40 → L3**。
8. uncertain 0 + 硬信号 25 = **25 → L3**（不确定只表示“没把握”，不是证据分，且封顶 L3）。
9. uncertain + 声学 20 = **35 → L3**。
10. uncertain + 持续情绪 5 = **5 → 不出线索**（不确定且无硬信号/声学）。
11. reported/fiction/joke/test + 硬信号 25 + 声学 20 = 45，若无**强**声学 → **不出线索**；有强声学 → **L3**。
12. real_risk 40 + 软词 5 = 45，若目标句命中 `target_risk_floor` → 分数抬到 55、等级 **L2**。

## 8. 黑话、时间与季节

- **黑话 0 分**：`WEIGHTS["slang"]=0`，`score_and_level` 不把 `slang` 计入分数；黑话也不是慢路径候选触发条件，只有其它证据产生线索时，才把命中的黑话作为证据链注释展示。
- **黑话语料**：`config/slang_terms.json`（当前 4 条：回家、月饼、查房、老地方），按文件 mtime 热加载；条目含 `weight/severity/conditions` 等维护字段，`conditions`（months/festivals/time_windows/rooms/required_context/exclude_context）只决定该条黑话**是否命中并显示注释**，不参与打分或定级。节日日历与时段按 Asia/Shanghai、事件自带时间判断。
- **时间/季节不参与判级**：`score_and_level` 不读时间；调用方传入的 `time_context/night/hour/event_time/room` 只写入 trace 的 `context` 字段。`build_context_review_prompt` 不注入事件时间/星期/节日/月份，并明确禁止把时间、季节作为 real_risk 理由。
- 判级使用**事件自带时间**（event.ts）取上下文窗口，不使用服务器当前时间。

## 9. 呈现与复核

- **实时消息**：来自 `transcripts`（文本 + 情绪 + 声学标签），没有 L1/L2/L3 等级。
- **线索证据链**：目标句转写、语义结论与理由、前后文条数、硬信号词、软风险词、声学事件/持续情绪、黑话注释、证据分与封顶原因；字段 `context_refs`、`audio_ref`、`grade_status`、`session_id`、`demo` 落库。
- **状态**：快通道 L1 文案为「即时告警，待上下文复核」；慢路径线索为「待复核」；自动复核只改 `grade_status/review_result/reviewed_by/reviewed_at`，不删除线索、不改历史等级。
- **音频**：线索保存 `audio_ref`，门户按权限回放；边缘片段缓存保留 7 天（`edge.yaml` 的 `cache.retain_days`）。

## 10. 配置、文件与回滚

| 配置项（`app/config.py:GradingConfig`） | 默认值 | 作用 |
|---|---|---|
| `mode` | `per_utterance`（`config.yaml.example` 与 `.142` 为 `context`） | `context` 启用本文快慢路径；改回 `per_utterance` 即回滚旧路径 |
| `context_window_s` | 60 | 会话上下文窗口（秒），决定慢路径 finalize 时间 |
| `context_prev` / `context_next` | 2 / 2 | 取前/后各 N 句 |
| `hard_signals` | 救命、捅死、自杀、想死、杀人了、上吊、烧炭、遗书、约死 | 快通道硬信号词表 |
| `context_cooldown_s` | 45 | 同会话慢路径出线索冷却 |
| `slang_path` | `config/slang_terms.json` | 黑话语料 |
| `edge_kws_text_levels` | `[1, 2]` | 可作弱文本证据的边缘词条等级 |
| `keyword_levels_path` | `config/keywords.levels.tsv` | 两级关键词表 |

实现文件：`app/grading_context.py`（纯函数：打分/封顶/上下文/prompt/委员会/兜底）、`app/pipeline.py`（快慢路径调度、落库、自动复核）、`app/config.py`（配置默认值）、`app/grading.py`（DANGER_PATTERNS、弱意图、边缘 KWS 证据、声学强事件）。

测试与评测：`scripts/test_grading_context.py`（纯函数断言）、`scripts/test_grading_rules.py`、`scripts/test_keyword_levels.py`；100 条语义评测见 [grading-eval-final-2026-12-08.md](grading-eval-final-2026-12-08.md)。

## 11. 边界与已知限制

- 硬信号与 `target_risk_floor` 都是**字面匹配**：词表外的说法（杀了他/别打我/刀架在脖子上等）不会触发快通道或 L2 兜底，只能靠语义分落 L3。
- `HAZARD_PATTERNS` 只排除 `QUOTE_MARKERS` 里的引用标记；「她跟我说…拿刀」「要是…拿刀」这类未列标记仍会被升级（100 条评测里 N12/N48 即由此产生 2 条语义误报）。
- 快通道语境门只覆盖 `HARD_NONLIVE_MARKERS` 列出的否定/假设/转述说法；「我没想自杀」不在其中，会先出 L1，需人工关闭（N44）。
- 具体边界用例、残余误报与复核方式见 [grading-boundaries-2026-12-07.md](grading-boundaries-2026-12-07.md)。
