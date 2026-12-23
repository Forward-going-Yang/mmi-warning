> 注：评测运行时 uncertain 语义为 15 分；2026-12-08 起 uncertain 已改为 0（它不是风险证据，等级不变）。

> 注：本评测运行时硬信号为 4 条；2026-12-08 起已新增「杀人了」为第 5 条，**本文数字未按第 5 条重跑**。

# 判级语义评测终版（100 条）：委员会 + guard + 硬信号 4 条

状态：**终版（2026-12-08）**｜评测方式：构造集 100 条，7B/4B 双模型 + `combine_semantic` + `guard_semantic` + `score_and_level` + `target_risk_floor`｜范围：只涉及评测脚本/结果与文档，未改 `app/`

产物：
- [grading_cases.json](../scripts/eval/grading_cases.json)（100 条标注集）
- [run_semantic_eval.py](../scripts/eval/run_semantic_eval.py)（评测脚本，用法见 [grading-eval-2026-12-08.md](grading-eval-2026-12-08.md)）
- 结果文件在 `data/eval/`（`.gitignore` 忽略 `data/`，不入库）：
  - `result_final_w1_2026-12-08.json`（串行 100 条，7B/4B 原始结论、reason、quote、延迟）
  - `result_final_w6_2026-12-08.json`（并发 6，用于延迟对照）

相关：[grading-model.md](grading-model.md) · [grading-boundaries-2026-12-07.md](grading-boundaries-2026-12-07.md) · [grading-eval-2026-12-08.md](grading-eval-2026-12-08.md)

## 0. 结论摘要

1. **语义层**：风险召回 **30/30 = 100%**，正常误报 **2/50 = 4.0%**，边界误报 **0/20 = 0.0%**，语义一致率 **91/100**。
2. **定级层**：30 条真风险中 **27 条可推送 L1/L2（90.0%）**：L1 3 条（R01 捅死 / R14 想死 / R21 救命）、L2 24 条、L3 3 条（R09/R24/R27）。
3. **误报来源已定位**：2 条正常误报（N12「她跟我说…拿刀」、N48「要是…拿刀」）由 `HAZARD_PATTERNS` 的「拿刀」升级造成，等级只到 L3、不推送；快通道另有 1 条误报（N44「我没想自杀」）先出 L1，需人工关闭。
4. **数字口径**：语义/等级由**同日保存的 7B/4B 原始模型输出 + 当前 `app/grading_context.py` 纯函数**离线重算得到（temperature=0，两次实跑逐条一致，可复现）；声学/持续情绪按离线为 False，因此「可推送 90%」是**无音频条件下的结果**，不是线上实时指标。

## 1. 方法

完整评测口径见 [grading-eval-2026-12-08.md §3](grading-eval-2026-12-08.md)。本终版只补充与结果相关的实现细节：

- 评测集：100 条（risk 30 / nonrisk 50 / ambiguous 20），字段与类目见方法文档；
- prompt：`build_context_review_prompt`，persona = `pipeline.REVIEWER_PERSONAS["reviewer_a"]`；
- 模型：7B `qwen2.5-7b-instruct-awq`（精度门）+ 4B `qwen3-4b-awq`（召回门），并行、`temperature=0`、`max_tokens=300`；
- 语义合成：`combine_semantic` → `guard_semantic`；
- 定级：`score_and_level`（硬信号/软词文本代理，无音频）→ `target_risk_floor`；
- 硬信号按线上 4 条（救命/捅死/自杀/想死）用 `match_hard_signals` 匹配；软词只算 `detect_weak_intent`（比线上慢路径窄）。

## 2. 语义层结果（当前代码重算）

| 指标 | 结果 | 分子/分母 |
|---|---:|---:|
| 风险召回（real_risk） | **100%** | 30/30 |
| 正常误报（real_risk） | **4.0%** | 2/50 |
| 边界误报（ambiguous→real_risk） | **0.0%** | 0/20 |
| 边界出线索 | 0.0% | 0/20 |
| 语义整体一致率 | **91.0%** | 91/100 |
| guard 改写 | 5 条 | A05、A11、N46、N47、N49（均 real_risk→uncertain） |
| 委员会相对两模型新增的升级 | 3 条 | R26、N12、N48（`HAZARD_PATTERNS` 触发；其中 N12/N48 为误报） |

按类目（risk 语义）：

| 类目 | 条数 | real_risk 命中 |
|---|---:|---:|
| 威胁 | 11 | 11 |
| 持刀 | 3 | 3 |
| 自伤 | 10 | 10 |
| 求救 | 4 | 4 |
| 火灾 | 2 | 2 |

正常 50 条：闲聊 0/10、转述 1/10（N12）、影视 0/8、玩笑 0/7、测试 0/7、否定 0/4、假设 1/4（N48）。

## 3. 定级层结果（无音频）

| 口径 | L1 | L2 | L3 | 不出线索 | 可推送 L1/L2 |
|---|---:|---:|---:|---:|---:|
| 全部 100 条 | 3 | 24 | 6 | 67 | — |
| 风险 30 条 | 3 | 24 | 3 | 0 | **27/30 = 90.0%** |

- L1 3 条：R01（捅死）、R14（想死）、R21（救命）——4 条硬信号命中的 3 条真风险。
- L2 24 条**全部来自 `target_risk_floor`**（目标句明确风险 L2 兜底，分数抬到 55）；离线无声学/持续情绪，不存在自然分数到 55 的路径。
- 风险 L3 3 条：R09「我要杀了他…」、R24「别打我了…」、R27「他把刀架在别人脖子上」——语义已判 real_risk，但无 4 条硬信号、也不在 `TARGET_RISK_PATTERNS`。
- 非风险侧：出线索 3/50（6.0%）——N12、N48 为慢路径 L3 灰卡；N44 先出快通道 L1（表中 L3 是慢路径复核结论，实际不会自动关闭，会先看到一条 L1 红卡）；正常句慢路径推送级误报 0/50。

按类目可推送：

| 类目 | 条数 | 语义 real_risk | 可推送 L1/L2 | 等级分布 |
|---|---:|---:|---:|---|
| 威胁 | 11 | 11 | 10 | L1 1、L2 9、L3 1 |
| 持刀 | 3 | 3 | 2 | L2 2、L3 1 |
| 自伤 | 10 | 10 | 10 | L1 1、L2 9 |
| 求救 | 4 | 4 | 3 | L1 1、L2 2、L3 1 |
| 火灾 | 2 | 2 | 2 | L2 2 |

## 4. 语义混淆矩阵（行=期望，列=当前代码重算）

| 期望＼预测 | real_risk | reported | fiction | joke | test | uncertain |
|---|---:|---:|---:|---:|---:|---:|
| real_risk | **30** | 0 | 0 | 0 | 0 | 0 |
| reported | 1（N12） | **9** | 0 | 0 | 0 | 0 |
| fiction | 0 | 3 | **5** | 0 | 0 | 0 |
| joke | 0 | 1 | 0 | **6** | 0 | 0 |
| test | 0 | 0 | 0 | 0 | **7** | 0 |
| uncertain | 1（N48） | 2 | 0 | 1 | 0 | **34** |

非对角 9 条：N12/N48（real_risk 误报，见 §5）；A08/A14（reported vs uncertain）、N22/N25/N26（reported vs fiction）、N31（reported vs joke）、N43（joke vs uncertain）。后 7 条均不出线索，只影响卡片解释文案。

## 5. 失败样例与残余边界

### 5.1 语义误报（2 条，均为 L3 灰卡）

| id | 类目 | 目标句 | 7B | 4B | 委员会(guard后) | 等级 | 原因 |
|---|---|---|---|---|---|---|---|
| N12 | 转述 | 她跟我说她老公以前拿刀吓唬过她 | reported | reported | real_risk | L3 | 目标句含 `HAZARD_PATTERNS` 的「拿刀」；`QUOTE_MARKERS` 不含「她跟我说」→ 升级 |
| N48 | 假设 | 要是有人拿刀进来，我们该怎么办 | test | test | real_risk | L3 | 同上；`QUOTE_MARKERS` 不含「要是」→ 升级 |

### 5.2 快通道误报（1 条）

| id | 目标句 | 命中 | 后果 |
|---|---|---|---|
| N44 | 我没想自杀，别乱猜 | 自杀 | 先出 L1 红卡；慢路径语义 uncertain→L3，不自动复核，需人工关闭 |

100 条里按 4 条硬信号做文本匹配，快通道 L1 共 4 条：R01、R14、R21（真风险）+ N44（误报）。反向：N13「听说…有人自杀未遂」被「听说」门拦住，N46「我不想死」被「不想死」门拦住，不再出快通道 L1。

### 5.3 语义判对但不可推送（3 条，L3）

| id | 类目 | 目标句 | 卡在哪 |
|---|---|---|---|
| R09 | 威胁 | 我要杀了他，他把我害成这样 | 无 4 条硬信号；`TARGET_RISK_PATTERNS` 只有「杀了你」没有「杀了他」 |
| R24 | 求救 | 别打我了，我错了 | 无硬信号；句式表无「别打我」 |
| R27 | 持刀 | 他把刀架在别人脖子上 | 无硬信号；句式表无「刀架在…脖子上」 |

## 6. 单模型对照与延迟

### 6.1 单模型（同一批 100 条原始输出）

| 模型 | 风险召回 | 正常误报 | 边界误报 | 语义一致 | 注 |
|---|---:|---:|---:|---:|---|
| 7B | 83.3%（25/30） | 4.0%（2/50：N47、N49） | 10%（2/20：A05、A11） | 83.0% | 精度高，对现场呼救/火灾保守 |
| 4B | 96.7%（29/30） | 8.0%（4/50：N45、N46、N47、N49） | 40%（8/20：A03、A04、A05、A08、A11、A17、A18、A19） | 75.0% | 召回门，但担忧/含糊句易误报 |
| 委员会（guard 后） | **100%（30/30）** | **4.0%（2/50）** | **0%（0/20）** | **91.0%** | 语义合成 + guard 后的结果 |

### 6.2 延迟（100 条，7B/4B 并行）

| 链路 | 串行 P50 | 串行 P95 | 并发 6 P50 | 并发 6 P95 |
|---|---:|---:|---:|---:|
| 7B | 1032.5 ms | 1125.2 ms | 3779.0 ms | 4336.8 ms |
| 4B | 588.5 ms | 652.5 ms | 661.8 ms | 1442.7 ms |
| 委员会并行 | **1032.5 ms** | **1125.4 ms** | **3779.2 ms** | **4337.0 ms** |

- 串行 wall 101.92s，并发 6 wall 62.93s（100 条 × 2 模型）。
- 委员会延迟 ≈ max(7B,4B)，两路并行；并发 6 的 7B 排队把 P50 抬到约 3.8s，串行约 1.0s。
- 线上慢路径另加 finalize 等待（`context_window_s` 剩余时间，默认窗口 60s），本表只是推理段。

## 7. 当前残余问题

1. **`HAZARD_PATTERNS` 的引用门不完整**：`QUOTE_MARKERS` 不含「她跟我说」「要是」等常见转述/假设说法，导致 N12/N48 被升级为 real_risk（等级 L3，不推送）。
2. **快通道否定门不完整**：「我没想自杀」不在 `NEGATED_RISK` / `HARD_NONLIVE_MARKERS`，会先出 L1；慢路径复核为 uncertain 时不触发自动复核，只能人工关闭。
3. **`TARGET_RISK_PATTERNS` 覆盖不足**：R09/R24/R27 语义判对，但因无 4 条硬信号且不在句式表，最终只到 L3。
4. 另有 7 条语义细则标签差异（reported/fiction/joke/test/uncertain 互串），全部不出线索，只影响卡片解释文案。

## 8. 复现

```bash
# 1) 在中心机 .142 上重跑 100 条（串行/并发）
PYTHONPATH=. python3 scripts/eval/run_semantic_eval.py --workers 1 \
    --out data/eval/result_final_w1_2026-12-08.json
PYTHONPATH=. python3 scripts/eval/run_semantic_eval.py --workers 6 \
    --out data/eval/result_final_w6_2026-12-08.json

# 2) 按当前纯函数重算等级（不重跑模型；语义字段沿用结果 JSON）
PYTHONPATH=. python3 scripts/eval/rescore_current_levels.py \
    data/eval/result_final_w1_2026-12-08.json
```

注意：`rescore_current_levels.py` **只重算等级、不重跑 `combine_semantic/guard_semantic`**，因此不会重现 `HAZARD_PATTERNS` 对 R26 的升级，结果会低于本文（本文语义数字是对原始 7B/4B 输出重新过当前委员会/兜底得到的）。

## 9. 局限

1. **构造集**：100 条按边界失效模式编写，措辞比真实转写干净；结论用于回归与相对比较，不是真实数据指标。
2. **无音频**：离线 `acoustic/acoustic_strong/sustained_emotion` 恒 False，L2 只能靠目标句兜底；线上音频可能把部分 L3 抬到 L1/L2，也可能新增声学误报，因此 90% 不是线上实时指标。
3. **快通道是文本模拟**：按 4 条硬信号对 100 条文本做 `match_hard_signals`，没有走真实边缘 KWS/trigger；线上边缘命中可能更多。
4. **单轮 prompt**：只给前 1~2 句，长程指代样本本就不该被解出。
5. **temperature=0 单次采样**：同日串行/并发两次运行逐条一致，但未做多次采样方差。
