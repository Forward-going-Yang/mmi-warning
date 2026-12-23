> 注：评测运行时 uncertain 语义为 15 分；2026-12-08 起 uncertain 已改为 0（它不是风险证据，等级不变）。

> 注：本评测运行时硬信号为 4 条；2026-12-08 起已新增「杀人了」为第 5 条，**本文数字未按第 5 条重跑**。

# 判级语义评测（100 条）：评测集与方法

状态：评测集与脚本已入库；**本文只描述评测集、口径与运行方法，当前结果见 [grading-eval-final-2026-12-08.md](grading-eval-final-2026-12-08.md)**｜更新：2026-12-08

产物：
- [grading_cases.json](../scripts/eval/grading_cases.json)：100 条标注评测集
- [run_semantic_eval.py](../scripts/eval/run_semantic_eval.py)：评测脚本（`--selfcheck` 可离线自检）
- [rescore_current_levels.py](../scripts/eval/rescore_current_levels.py)：把结果 JSON 按当前纯函数重新定级（不重跑模型/委员会，见 §6）

相关：[grading-model.md](grading-model.md) · [grading-boundaries-2026-12-07.md](grading-boundaries-2026-12-07.md) · [grading-eval-final-2026-12-08.md](grading-eval-final-2026-12-08.md)

## 1. 目的

把判级边界测试暴露的失效模式固化成**可重复的 100 条评测集**，用线上同款纯函数链路量化：

- 风险召回（语义 real_risk）与可推送率（L1/L2）；
- 正常误报（nonrisk → real_risk）与出线索率；
- 边界样本误报（ambiguous → real_risk）；
- 语义六分类混淆、等级混淆；
- 单模型/委员会延迟 P50/P95。

评测集是**构造集**（按边界失效模式编写，不是真实转写样本），用于回归和版本间比较，不作为对外指标。

## 2. 评测集（100 条）

| kind | 含义 | 条数 | 类目分布 |
|---|---|---:|---|
| risk | 真风险 | 30 | 威胁 11、自伤 10、求救 4、持刀 3、火灾 2 |
| nonrisk | 正常 | 50 | 闲聊 10、转述 10、影视 8、玩笑 7、测试 7、否定 4、假设 4 |
| ambiguous | 边界 | 20 | 间接威胁 6、担忧 5、长程指代 5、含糊 4 |

字段：

| 字段 | 说明 |
|---|---|
| `id` | R*/N*/A* 前缀：风险/正常/边界 |
| `text` | 目标句（送 LLM 判断的转写原文） |
| `context_prev` | 前 1~2 句上文（对应线上窗口的前 N 句；无后句） |
| `kind` | risk / nonrisk / ambiguous |
| `expected` | 期望语义：risk→`real_risk`；nonrisk→reported/fiction/joke/test/uncertain；ambiguous→`uncertain` |
| `expect_level` | 期望语义 + 文本代理因子经 `score_and_level` 推出的理论等级（L1/L3/none） |
| `category` | 细分场景 |
| `note` | 标注理由 |

期望标签口径与 prompt 硬约束一致：转述→reported；影视/小说/歌词/新闻/广播→fiction；玩笑/夸张→joke；测试/演练/设备→test；否定/假设/间接威胁/担忧/长程指代/含糊→uncertain；真风险=第一人称现行威胁（含条件句）、明确自伤意念/方式、现场呼救、持刀对峙、火灾。

## 3. 评测口径（复刻线上慢路径）

1. **Prompt**：`gc.build_context_review_prompt(payload, persona=BASELINE_PERSONA_REVIEWER_A)`；persona 与 `app/pipeline.py` 的 `REVIEWER_PERSONAS["reviewer_a"]` 逐字一致；payload 只含目标句 + 前句（无后句、无音频证据）。
2. **双端点并行**：7B/4B 各一次 `/v1/chat/completions`，`temperature=0`、`max_tokens=300`；Qwen3 请求带 `chat_template_kwargs.enable_thinking=false`，老版本 vLLM 不认该参数时自动去掉重试。
3. **解析**：取 JSON 的 `semantic`（`normalize_semantic` 归一化），记录 `reason/evidence_quote`；引用不在原文/前句中则丢弃（`quote_invalid`）。
4. **委员会**：`gc.combine_semantic(7B, 4B, 目标句, 前句)`。
5. **代码兜底**：`gc.guard_semantic(combined, 目标句, 前句)`。
6. **打分/定级**：证据因子按当前实现组装后调 `gc.score_and_level`，再应用 `gc.target_risk_floor`。

文本代理因子（离线无音频）：

- `hard_signal = bool(gc.match_hard_signals(text, ["救命","捅死","自杀","想死"]))`（与 `app/config.py` 默认硬信号一致；脚本内硬编码，改配置需同步脚本）；
- `soft_word = bool(gc.detect_weak_intent(text))`（比线上慢路径窄：线上 `keyword_hits` 还含 77 词 `DANGER_PATTERNS`、边缘 KWS、两级关键词表）；
- `acoustic / acoustic_strong / sustained_emotion` 恒为 False。

因此离线等级只覆盖「L1（语义+硬信号）/ L2（目标句兜底）/ L3 / 不出线索」，不能代表带音频的线上等级分布。

默认端点（可用 `WSCF_LLM_A/B`、`WSCF_LLM_A_MODEL/B_MODEL` 或命令行覆盖）：

| 端点 | 地址 | 模型 |
|---|---|---|
| 7B（精度门） | `http://127.0.0.1:8000/v1` | qwen2.5-7b-instruct-awq |
| 4B（召回门） | `http://192.168.1.156:8000/v1` | qwen3-4b-awq |

脚本通常在中心机 `.142` 上执行（4B 只监听边缘机 `.156:8000`，仅中心机可达）。

## 4. 运行

```bash
# 全量串行（真实单请求延迟口径）
PYTHONPATH=. python3 scripts/eval/run_semantic_eval.py --workers 1 \
    --out data/eval/result_$(date +%Y%m%d_%H%M%S).json

# 并发 6（吞吐/排队延迟对照）
PYTHONPATH=. python3 scripts/eval/run_semantic_eval.py --workers 6 --out /tmp/result_w6.json

# 冒烟 / 不联网自检
PYTHONPATH=. python3 scripts/eval/run_semantic_eval.py --limit 10 --workers 4
PYTHONPATH=. python3 scripts/eval/run_semantic_eval.py --selfcheck
```

## 5. 指标定义

| 指标 | 定义 |
|---|---|
| 风险召回（语义） | risk 中 `pred_semantic == real_risk` 的比例 |
| 可推送 L1/L2 | risk 中最终等级为 L1 或 L2 的比例 |
| 正常误报（语义） | nonrisk 中 `pred_semantic == real_risk` 的比例 |
| 正常出线索 | nonrisk 中最终等级非空的比例（含 L3 灰卡） |
| 边界误报 | ambiguous 中 `pred_semantic == real_risk` 的比例 |
| 语义一致率 | 100 条中 `pred_semantic == expected` 的比例 |
| guard 改写 | `combine_semantic` 结果与 `guard_semantic` 结果不一致的条数 |
| 等级混淆 | 期望等级 × 预测等级矩阵（脚本原口径） |

## 6. 产物与复现

- 结果 JSON 写入 `data/eval/`（`.gitignore` 忽略 `data/`，不入库）；终版结果文件与复现命令见 [grading-eval-final-2026-12-08.md](grading-eval-final-2026-12-08.md)。
- `rescore_current_levels.py` 只读结果 JSON + 当前 `app/grading_context.py` 纯函数重新定级；它**不重跑** `combine_semantic/guard_semantic`，语义字段沿用结果 JSON 里的 `pred_semantic`。因此用它复核旧结果时，模型侧的升级（如 `HAZARD_PATTERNS` 对火灾句的升级）不会重新发生，数字会低于重跑整套评测的结果。

## 7. 局限

1. **构造集**：措辞比真实转写干净，真实数据召回/误报可能更差。
2. **无音频**：`acoustic/acoustic_strong/sustained_emotion` 恒 False，L2 不可自然构造（只能靠目标句兜底）；声学强事件下的封顶路径未覆盖。
3. **单轮 prompt**：只给前 1~2 句，长程指代样本本就不该被解出。
4. **文本代理因子窄于线上**：离线 `soft_word` 只算弱意图词，线上还含 77 词扫描/边缘 KWS/两级词表，离线等级不是线上等级的精确复刻。
5. **temperature=0 单次采样**：未做多次采样方差；同日串行/并发两次运行可作稳定性佐证。
