# 判级评测（AI-QA）· 规则 vs 主判

> 任务书：`plan/AI-QA-判级评测-任务书-2026-12-16.md` · 合同：`plan/判级收口-总计划-2026-12-16.md` §1.4
> 写域：本目录脚本 + `tests/test_eval_*.py` + `data/eval/*` 评测 JSON/MD；**只读产品代码**。

## 1. 文件

| 文件 | 作用 |
|---|---|
| `source_priority_cases.json` | 评测集：100 条回归（risk 30 / nonrisk 50 / ambiguous 20，含人工 `expect_risk_dir`）+ 10 条演示台词 |
| `grading_replay.py` | 回放内核：规则-only 链与主判链（只读 `app.grading*` / `app.threat_lexicon`） |
| `source_priority.py` | 选源评测 CLI：指标、分方向 `source_priority` 建议、冲突消解模拟、JSON 输出 |
| `regression_report.py` | 回归报告：选源前后 / 合并开关前后 / 批注只解释前后 + 门禁 |
| `../../data/eval/source_priority.json` | 机器可读结果（生成物，`data/` 在 .gitignore 内） |
| `../../data/eval/regression_report_2026-12-16.md` | 中文回归报告（生成物） |

## 2. 两条链路（与线上口径对应）

- **规则-only**：复刻 `app/pipeline.py` 慢路径 rules 分支——`threat_lexicon` 直接威胁门/九类守卫 →
  `grading_context.decide_rules_only`（含 2026-12-16 合同 §1.5 的七方向打分与歧义 `danger`）→
  再套 P0-1「想死」条件化分级；方向取 `decide_rules_only.risk_dir`，冲突入参方向另记
  `rule_source_dir`（`risk_dir_for_text → risk_dir_strong_rule`，与 pipeline 冲突消解一致）。
- **主判**：真实 7B/4B 委员会输出 → `combine_semantic → guard_semantic → score_and_level →
  target_risk_floor / conditional_self_harm_level`，与 `run_semantic_eval.py::run_case` 的
  委员会后处理等价。等级默认取 12/08 实跑记录 `pred_level`（`--model-level replay` 可改今日链路重算）。
- **冲突消解模拟**：直接调用产品 `grading_context.resolve_source_conflict`（`--live` 才会真调模型）。

## 3. 数据来源（不伪造）

- 评测集标签：沿用既有 100 条语义标注，本次新增 `expect_risk_dir` 人工方向标注（判级标准 v2 七类）；
  演示台词取自 `data/eval/llm_cases.jsonl` 的演示口径标注。
- 主判输出：`data/eval/result_final_w1_2026-12-08.json`（真实 7B/4B 委员会实跑，temperature=0）。
- 评测机无 LLM 端点时默认回放该记录；有端点可用 `--live` 重跑（需 `WSCF_LLM_A/B`）。

## 4. 用法

```bash
.venv/bin/python scripts/eval/source_priority.py                  # 全量 100 条 → data/eval/source_priority.json
.venv/bin/python scripts/eval/source_priority.py --limit 20       # 小批冒烟（指标仅参考）
.venv/bin/python scripts/eval/source_priority.py --dry-run        # 只跑规则路，不出模型建议
.venv/bin/python scripts/eval/source_priority.py --live           # 实时调用 7B/4B（需端点）
.venv/bin/python scripts/eval/source_priority.py --model-level replay   # 用今日链路重算主判等级
.venv/bin/python scripts/eval/regression_report.py                # 回归报告 + 门禁
.venv/bin/python -m pytest tests/test_eval_source_priority.py -q
```

## 5. 指标口径

- 方向准确率：预测 `risk_dir == expect_risk_dir`（含 none）；另按风险集/正常边界拆分。
- 等级准确率：预测等级 == `expect_level`（none/L1/L2/L3）。
- L1 精确率：预测 L1 中真实风险（`expected=real_risk`）占比；L1 召回率：人工 L1 中被判 L1 占比。
- 漏判率：风险 30 条中预测无线索；可推送召回：风险 30 条中 L1/L2。
- 误报率：正常/边界 70 条中 L1/L2。
- 冲突：仅统计产品 `resolve_source_conflict` 真正会触发的用例（双方方向都非 none 且不同、主判等级存在）。

## 6. 局限

- 离线无音频：`acoustic` / 声学强事件 / 持续情绪恒 False（规则与主判同口径），不代表线上含声学时的绝对值。
- 主判为 12/08 记录回放：产品 12/15 后收窄 L1 硬信号、缺 confidence，今日链路重算等级会偏少（结果 JSON 有 `level_origin_reference` 对照）。
- `expect_level` 与该次主判同轮标注，等级准确率对主判有同源乐观偏差；方向标注为本次新增，方向对比更独立。
- 产品代码在并行开发中：结果 JSON 带 `provenance.product_code_sha256`，复现前先比对指纹。
