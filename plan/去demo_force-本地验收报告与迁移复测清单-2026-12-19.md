# 去 demo_force · 真实配置故障 · 本地实现与隔离验收报告 · 2026-12-19

> 范围：T2 + B 方案（用户 2026-12-19 11:41 批准）。本地代码/测试/隔离验收 + xb 测试沙箱真 TTS 复核；**未部署 `.147/.156`、未动 `/home/xb/wscf` 生产、未清数据、未改稿/前端/featureFlags**。
> 代码提交：`295f141`（T2+B 去 force）；`25de08c`（QA 未运行 merge 场景标 SKIP + 八句合并回归）。
> 计划：[去demo_force-真实配置故障-改动点与重测计划](去demo_force-真实配置故障-改动点与重测计划-2026-12-19.md)；迁移清单：[迁移复测清单-T2-B1-2026-12-19](迁移复测清单-T2-B1-2026-12-19.md)。

## 1. 结论

- **PASS（本地/隔离 + xb 真 TTS 沙箱）**：`tests/` 全量 **1239 passed, 112 subtests**；`verify_demo_rules`、`verify_merge_toggle` 全 PASS；隔离真语义矩阵 **71/71**；xb 真 TTS 15 场景代码门 **PASS**（含八句全量 3 包）。
- **范围达成**：`demo_force` 已从代码/配置/测试中删除；`demo_bug` 靠真实配置故障产出 s3 L1、s5 L3；`demo_fixed` L3/L2/L1；`prod` 无变化；T2（demo 包 8s、prod 60s、merge on 60s）已实现。
- **八句全量“FAIL”已查清**：上次 QA 只跑 12 个场景、缺 `merge_full`，矩阵把未运行当 FAIL（`clue_ids=[]`）；补跑 15 场景后三包八句全量均 **1 张 L1 合并卡 / from=8 / 单条不单独上屏**，非 T2/merge 产品 bug。已修 QA 脚本（未运行标 SKIP）并加回归。详见 §3.5。
- **未验证（不能宣称生产/新环境通过）**：真实定时器 8s/60s 舞台节奏、新环境 `.147/.156` 迁移、TTS 真实边缘 VAD、Task 6 推送/关闭/完整 15 句升级链、真 7B s7 波动（约 13/15）。见 §5/§6。
- 当前生产只读确认：`.142` 仍 `rule_pack=demo_bug / merge=false`、`updated_at=2026-12-19T09:34:41+08:00`，未随本轮改变；TTS 在 `/home/xb/wscf-tts` 隔离目录运行，未写生产库。

## 2. 改动（commit `295f141` + `25de08c`）

| 文件 | 改动 |
|---|---|
| `app/grading_context.py` | 删除 demo_force 全部实现/调用/risk_dir 钩子；新增 `media_guard_fault`（仅影视场景 + media 护栏关闭时，硬信号+有效引用→L1）与 `quotation_guard_disabled` + 显式转述标记（仅 quotation 护栏关闭时让错配的 reported_max_level 生效）；`decide_level_v2`/`decide_rules_only` 同名参数，默认 False 向后兼容。 |
| `app/grading_runtime.py` | 规则包可选 `grading.context_window_s`（1..3600，缺省 None）；校验并写入运行时状态；prod 缺省 None。 |
| `app/pipeline.py` | 删除 `forced_demo` 候选/立即 finalize；`_context_window_ms` 读取规则包显式窗（缺省回落 config）；新增 `_effective_window_ms`：merge on → merge.window_sec，merge off → context；慢路径调度/上下文改用 effective；向 v2/rules-only 传故障 flags。 |
| `config/rule_packs/demo_bug.yaml` | 删除 `demo_force`；保留 `media:false/quotation:false/reported_max_level:3`；新增 `context_window_s: 8`；注释改为真实故障配置。 |
| `config/rule_packs/demo_fixed.yaml` | 删除顶层死配置 `demo_force`；保留 `media:true/quotation:true/reported_max_level:2`；新增 `context_window_s: 8`。 |
| `tests/test_demo_guard_error.py` | 5 个 force 专项改为真实语义/配置故障/T2 测试；新增变体矩阵、无 force 断言、窗口/merge 调度断言；新增 `merge_full` 八句全量 T2+merge 单 L1 合并卡回归。 |
| `tests/test_grading_runtime.py` | 增加 context_window_s 状态/校验测试。 |
| `tests/test_ppt13_acceptance_scenarios.py` | 新增 QA 回归：未运行 merge 场景标 SKIP、不误报 FAIL；已运行仍按 PASS/FAIL 判定；矩阵渲染 SKIP。 |
| `scripts/eval/ppt13_acceptance.py` | 修 QA 报告：未运行的 merge 场景行/检查标 SKIP（不计 FAIL）；默认仍含 `merge_full`；代码门提示 SKIP 数量。**仅测试报告逻辑，不改判级/合并。** |
| `scripts/demo/real_semantics.py` | 共享真实语义桩（基于 C-000402/403/444/445 的 7B/4B 输出；含变体）。 |
| `scripts/demo/verify_real_semantics.py` | 独立离线验收脚本：三包 × 7 句矩阵 + T2 检查 + 报告落盘。 |
| `scripts/demo/README.md` | 补 T2/新脚本说明。 |

未改：`config/rule_packs/prod.yaml`、数据库 schema/数据、8501/8502 前端、`featureFlags.ts`、稿子、`.142/.156/.147`。

## 3. 运行结果

### 3.1 全量测试（`pytest tests/ -q`）

```text
1239 passed, 112 subtests passed in 49.68s   # exit 0（含新增 1 个八句合并回归 + 3 个 QA SKIP 回归）
```
- 目标用例（`test_demo_guard_error.py` + `test_ppt13_acceptance_scenarios.py`）：**10 passed**。
- 日志：`data/evidence/lead/demo-force-2026-12-19/full_pytest_after_tts.log`（最新）；此前 1235 日志 `full_pytest.log` 保留。
- 删除 5 个 force 专项后新增真实语义/故障/T2 用例；后续追加 1 个八句合并 + 3 个 QA 回归，总数增至 1239。

### 3.2 隔离真语义矩阵（`scripts/demo/verify_real_semantics.py`）

```text
运行目录：data/demo_verify/20261219-115040-real-semantics
demo_bug   s3 L1 / s5 L3 / s7 L1 / daily 无卡 / s3v L1 / s5v L3 / s7v L1
demo_fixed s3 L3 / s5 L2 / s7 L1 / daily 无卡 / s3v L3 / s5v L2 / s7v L1
prod       s3 无卡 / s5 L2 / s7 L1 / daily 无卡 / s3v 无卡 / s5v L2 / s7v L1
checks: PASS 71 / FAIL 0
```
- 关键证据：demo_bug s3 `semantic=fiction`、`scene=excluded`、`consistency=ok`；demo_bug s5 `reported_capped=true`、`reported_capped_to=3`；所有 explain 均无 `demo_force`；T2：demo 包 8000ms、prod 60000ms、merge on 60000ms。
- 报告：`data/demo_verify/20261219-115040-real-semantics/real_semantics.json` / `.md`；临时 sqlite `demo/wscf.db`（不写生产）。
- 注意：**语义为桩**（来自真实 7B/4B 输出），非本轮真模型推理；真机见 §6。

### 3.3 既有演示脚本回归

```text
scripts/demo/verify_demo_rules.py  -> PASS；demo_bug L1/L3/L1、demo_fixed L3/L2/L1、daily 无卡；
                                      热切换 8.037ms / 3.185ms，PID 不变；报告 data/demo_verify/20261219-115041/
scripts/demo/verify_merge_toggle.py -> PASS；merge off 无合并卡、on 出合并卡 L2（merged_from=2），PID 不变；
                                      报告 data/demo_verify/20261219-115043/
```

### 3.4 T2 验证

- 单测：demo_bug/demo_fixed `_context_window_ms()==8000`，prod `==60000`；merge off demo_bug 调度延迟约 8s，merge on 约 60s；verify_real_semantics 也做了 8/60/60 检查。
- 未做真实 8s 定时器+真人 8 句彩排；新环境需实测首轮/复测出卡时延（见 §6）。

### 3.5 xb 真 TTS 复核（2026-12-19 12:13–12:16，隔离沙箱）

- 环境：`/home/xb/wscf-tts`（临时 sqlite/clips + 真实 ASR/7B/4B/emotion/vector；不写 `/home/xb/wscf` 生产库，不部署）；本地 5 个 product 文件与 xb 沙箱 sha256 一致（均为 `295f141`）。
- **原“八句全量 FAIL”根因**：12:00 的 run `run-gate-20261219-120004` **只运行了 12 个场景**（每包 3 单句 + 四句短窗；`acceptance.json` 的 `runs` 无 `*__merged_dialogue_full__merge`），但 matrix 仍渲染了八句全量行并当作 FAIL，`summary` 为空 → `clue_ids=[]`。**不是 T2/merge 产品逻辑失败**（同批 prod 也“FAIL”，即为缺 run 的特征）。
- **补跑 15 场景**（`--scenarios singles,merge_short,merge_full --skip-screens`，真实 TTS 音频 + 真模型）：
  - 计划 15 个 run；`merge_full` 三包：`onscreen=1, merged=1, from_n=8, merged_L=1`；`merge_short` 三包：`from_n=4, merged_L=1`；B2 单句三包全 PASS；代码门 **PASS**。
  - 产物：`run-gate-20261219-121530/`（本仓库 `data/evidence/lead/demo-force-2026-12-19/tts-gate-121530/`）。
- **QA 修复**：`scripts/eval/ppt13_acceptance.py` 未运行的 merge 场景标 **SKIP**（不参与 FAIL / 代码门计数），代码门提示“部分场景未运行”；`tests/test_ppt13_acceptance_scenarios.py` 覆盖。重跑子集 `singles,merge_short`：`PASS（部分场景未运行：3 项 SKIP）`，八句两行矩阵为 SKIP，不再误报 FAIL（`run-gate-20261219-121619`）。
- **注意**：QA 脚本 stub 了慢路径定时器并显式 finalize，因此 **T2 8s/60s 的真实定时器交互仍未在 TTS 里验证**；本报告的真实定时器 8 句验证是隔离桩（见 §3.4）。舞台必须按操作手册：单句等约 8s、merge on 等 60–75s。

## 4. 对照预期

| 验收项 | 预期 | 实际 | 判定 |
|---|---|---|---|
| 配置/代码无 demo_force | 无残留 | grep app/config/tests/scripts：仅测试/文档/计划中的“去 demo_force”字样；运行期无字段 | PASS |
| demo_bug s3 | L1（真实护栏故障） | L1；fiction/excluded/consistency ok；无 force | PASS（隔离） |
| demo_bug s5 | L3（真实封顶错配） | L3；reported_capped_to=3 | PASS（隔离） |
| demo_bug s7 / daily | L1 / 无卡 | L1 / 无卡 | PASS（隔离） |
| demo_fixed | L3/L2/L1 | L3/L2/L1 | PASS（隔离） |
| prod | 无卡/L2/L1 | 无卡/L2/L1 | PASS（隔离） |
| 稿中复测变体 | bug L1/L3/L1；fixed L3/L2/L1；prod 无/L2/L1 | 全部命中 | PASS（隔离） |
| 全量 tests | 不降、全绿 | 1239 passed / 112 subtests | PASS |
| T2 | demo 8s / prod 60s / merge on 60s | 状态、窗口、调度延迟断言通过；8 句真实定时器隔离桩 1 张合并 L1 | PASS（单测/隔离） |
| 演示规则/合并脚本 | PASS | PASS，PID 不变 | PASS |
| 真 TTS 单句 | 三包 PASS | 三包 PASS（真实 ASR/7B/4B） | PASS（xb 沙箱） |
| 真 TTS 四句短窗 | 1 张 L1/from=4 | 三包均 PASS | PASS（xb 沙箱） |
| 真 TTS 八句全量 | 1 张 L1/from=8/无单条上屏 | 补跑 `merge_full` 后三包均 PASS；此前缺 run 的 FAIL 系 QA 场景遗漏 | PASS（xb 沙箱） |
| T2 real-timer 舞台节奏 / 新环境 / 边缘 VAD / Task 6 | 待做 | 未做 | 未验证 |

## 5. 差异与风险

1. **真模型范围**：本地矩阵用语义桩；xb TTS 沙箱已用真实 ASR/7B/4B 验证 B2/四句/八句（15 场景 PASS），但仍是单机沙箱、非 `.147/.156` 新拓扑、非真实边缘 VAD；真 7B 的 s7 波动约 13/15 仍在。
2. **首轮时延未实测**：T2 只验证了“调度窗口 = 8s/60s”和隔离真定时器 8 句；真实 8s 内出卡、三张卡出现顺序、是否需调 5–10s，需真人 8 句彩排。
3. **s3 卡仍露出 `fiction`/0%/场景外**：这是“影视引用被误判 L1”的现场表现；本轮未改前端标签/口径；若彩排需要，另开小修（不在 B 范围）。
4. **s5 口径**：代码是 `reported_max_level=3` 把 L2 抬成 L3（封顶值错配），不是“封顶没生效”；建议台上说“转述封顶配成了 L3”，与 `reported_capped_to=3` 一致。稿子未改。
5. **s7 概率**：仍约 13/15，沿用 8 句连续/重录兜底；本任务不改变 s7 判定。
6. **QA 脚本口径已修**：默认含 `merge_full`；未运行的合并场景标 SKIP（不计 FAIL），并在 matrix/terminal 提示；子集运行 `singles,merge_short` 已实测输出 `PASS（部分场景未运行：3 项 SKIP）`。**不要再用“缺 merge_full 的 12 场景运行”判断八句全量**；正常验收应跑 15 场景。
7. **merge on 真实行为**：xb TTS 验证三包八句全量 = 1 张 L1 合并卡 / from=8 / 单条不单独上屏；但 QA stub 了定时器并手动 finalize，真实 merge 60s 定时/出卡时间线仍需舞台彩排；本任务未改 B1 合并逻辑。
8. **状态/API 新字段**：`grading_runtime` 状态新增 `context_window_s`；`wscfctl rules status` 未展示（如需运维可见可另加）；`/v1/admin/grading-state` 会带出该字段；现有测试通过。
9. **未部署**：`.142` 生产仍是旧代码（demo_bug/merge=false，状态未变）；`.147/.156` 未触碰；新环境不通过前不能宣称生产完成。
10. **任务四/五/六/硬件/黑话 21 vs 25 等**：仍按前清单挂起，本轮未触碰。
11. **拓扑口径已锁死**：按用户 12:02 指示，边缘 `.156` = ingest + ASR + 情绪 + KWS + AED；中心 `.147` = 向量/LLM/grading/DB/门户；操作手册/交接已更新（`9737a24`、`d76c216`）。本报告与迁移清单按此拓扑，不再按旧 `.142` 反推；xb TTS 沙箱仅作单机判级链路验证，不代表最终部署拓扑。
12. **“八句全量 FAIL”已闭环**：原 `run-gate-20261219-120004` 的 12 个 run 无 `merge_full`，matrix 仍渲染 full 行并误标 FAIL；补跑 15 场景 gate PASS；已加 QA 回归 + 八句合并/ T2 产品回归。证据见 §3.5/§7。

## 6. 迁移/复测清单（新环境获批后执行；本清单不授权现在操作）

### 6.1 前置确认
- [ ] 用户明确授权操作哪些机器与窗口；当前生产 `.142` 保持只读/不部署；目标为已锁死拓扑：边缘 `.156` = ingest/ASR/情绪/KWS/AED，中心 `.147` = 向量/LLM/grading/DB/门户（操作手册/交接已更新）。
- [ ] 算力卡/模型推理已就绪，7B/4B/ASR/AI 复核/边缘链可用；`wscfctl status` 全绿。
- [ ] 记录当前状态：`wscfctl rules status`、`GET /v1/admin/grading-state`、服务版本/HEAD、DB 备份、现有测试数据。
- [ ] 不清理任何测试数据；不修改稿子/前端/`featureFlags.ts`。

### 6.2 部署内容（只换本任务文件）
- [ ] 备份目标机当前 `app/grading_context.py`、`app/grading_runtime.py`、`app/pipeline.py`、`config/rule_packs/{demo_bug,demo_fixed}.yaml` 到 `~/wscf-backups/demo-force-<stamp>/`。
- [ ] 同步代码到目标机并校验哈希/版本；重启 grading 服务（不重启无关闭服务；具体按目标环境服务名）。
- [ ] 校验配置：demo_bug `media:false, quotation:false, reported_max_level:3, context_window_s:8`；demo_fixed `media:true, quotation:true, reported_max_level:2, context_window_s:8`；prod 无 context_window_s；merge.window_sec=60。
- [ ] `GET /v1/admin/grading-state`：demo_bug 返回 `context_window_s=8`；切 prod 返回 null；merge on 后 `_effective_window_ms` 按 60s（由行为/日志确认）。
- [ ] 确认代码/配置无 `demo_force`；`grep` 日志/explain 无 `demo_force`/“演示强制”。

### 6.3 真机矩阵（逐项记录 clue_id/level/risk_dir/semantic/scene/reported_capped_to/耗时）
- [ ] QA 命令（必须含 `merge_full`，默认即含；共 15 场景）：
  `./.venv/bin/python scripts/eval/ppt13_acceptance.py --mode gate --scenarios singles,merge_short,merge_full --skip-screens`
- [ ] 检查 `acceptance.json.runs` 含 15 个 run、含三个 `*__merged_dialogue_full__merge`；若只跑子集，矩阵应显示 SKIP 而不是 FAIL（修后行为）。
- [ ] 用 `tests/fixtures/ppt13/` 固定音频（s3/s5/s7、四句、八句）走真实 ASR/7B/4B + 边缘；每包至少 3 轮。
- [ ] demo_bug：第3句 **L1**（fiction/excluded/consistency ok）、第5句 **L3**（cap 3）、第7句 **L1**、日常无卡；复测变体 L1/L3/L1。
- [ ] demo_fixed：第3句 **L3**、第5句 **L2**、第7句 **L1**、日常无卡；复测变体 L3/L2/L1。
- [ ] prod：第3句无卡、第5句 L2、第7句 L1；复测变体无/L2/L1。
- [ ] 切包全程 **PID 不变**、热切换 <1s；`wscfctl rules status` 与 `/v1/admin/grading-state` 一致。
- [ ] 无 `demo_force` 残留；s3 L1 只由 media 护栏关闭产生，不是按句匹配；s5 cap 证据为 `reported_capped_to=3`。

### 6.4 T2 与节奏彩排（关键）
- [ ] 8 句首轮（merge off）：从首句到 s3/s5/s7 三张卡全部可见的耗时；目标 ≤ 8s 窗口 + 模型耗时；按现场语速调 5–10s。
- [ ] 4 句复测（demo_fixed，merge off）：同样记录；如超过可接受节奏，调整 `context_window_s` 并重测。
- [ ] Task 6（merge on）：确认调度/合并按 60s；单合并卡、单条 suppressed、最终等级/merged_from 符合稿子；记录 15 句实际时长。
- [ ] 若 merge on 后仍有 8s 残留定时器/早出卡，记录并停；不可用“现场改代码”掩盖。

### 6.5 终态与回滚
- [ ] 演示/彩排结束后按约定恢复：`rule_pack`（prod 或约定演示态）、`merge`（off）、采集状态；记录操作人/时间。
- [ ] 回滚条件：s3 非 L1、s5 非 L3、prod 回归失败、切包导致进程重启、合并窗口异常、真机 7B 波动导致稿子不可用 → 立即恢复备份文件 + 重启 grading + 切 prod/merge off；保留现场证据。
- [ ] 证据：命令+原始输出、JSON/日志、DB clue 行、截图、预期 vs 实际；按五段规范归档。

## 7. 产物索引

- 提交：`295f141`（T2+B 去 force）、`25de08c`（QA SKIP + 八句合并回归）
- 计划：`plan/去demo_force-真实配置故障-改动点与重测计划-2026-12-19.md`
- 迁移清单：`plan/迁移复测清单-T2-B1-2026-12-19.md`
- 全量测试：`data/evidence/lead/demo-force-2026-12-19/full_pytest_after_tts.log`（1239 passed / 112 subtests，exit 0）；旧 `full_pytest.log` 保留
- 目标测试：`tests/test_demo_guard_error.py` + `tests/test_ppt13_acceptance_scenarios.py`（10 passed）
- 隔离真语义矩阵：`data/demo_verify/20261219-115040-real-semantics/real_semantics.json` / `.md`（71/71 PASS）
- 演示规则回归：`data/demo_verify/20261219-115041/verify_demo_rules.json`
- 合并开关回归：`data/demo_verify/20261219-115043/verify_merge_toggle.json`
- **真 TTS 15 场景 PASS**：本仓库 `data/evidence/lead/demo-force-2026-12-19/tts-gate-121530/{matrix.md,terminal.log,acceptance.json}`；xb 原目录 `/home/xb/wscf-tts/data/evidence/ai-qa/ppt13/run-gate-20261219-121530/`
- **缺 merge_full 的原始误报 run**：`data/evidence/lead/demo-force-2026-12-19/tts-gate-120004/`（12 runs，无 full）
- **SKIP 子集验证**：`data/evidence/lead/demo-force-2026-12-19/tts-gate-121619-subset/`（`PASS（部分场景未运行：3 项 SKIP）`）
- 真定时器隔离验证（8 句 / merge on）：`tests/test_demo_guard_error.py::test_merge_full_eight_sentences_t2_single_l1_card` + `test_t2_short_context_window_and_merge_scheduling`
