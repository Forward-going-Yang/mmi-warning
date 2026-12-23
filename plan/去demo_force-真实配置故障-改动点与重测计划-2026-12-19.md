# 去 demo_force · 真实配置故障 · 改动点与重测计划 · 2026-12-19

> 依据：用户 2026-12-19 11:31 拍板「选 B：删掉 demo_force，让 demo_bug 通过真实的护栏/场景配置错误产出第3 L1、第5 L3；demo_fixed L3/L2；prod 不变；demo_fixed 顶层死配置顺手删掉」。
> 本文件只出改动点与重测计划；**不改 .147/.156 生产、不改 DB、不部署、不清理数据**。实现待确认后另起提交。
> 当前 HEAD：`6af7c1b`；线上 `.142`：`demo_bug` / `merge=false`；本地工作区 clean（本轮仅新增本计划）。

## 0. 结论

1. **可行**：我在隔离 harness 里用「真实 7B 输出的语义桩 + 产品判级代码」做了 monkeypatch 原型（未改产品文件），三包矩阵已得到：**demo_bug s3=L1、s5=L3、s7=L1、daily 无卡；demo_fixed s3=L3、s5=L2、s7=L1；prod s3 无卡、s5=L2、s7=L1**。没有按句匹配，也没有 demo_force。
2. **删 demo_force 会连带删掉两件事**：① 目标句被强制进入候选；② 目标句立即 finalize。自然候选仍会产生，但会等 `context_window_s`（现 60s）才出卡。**不补时延方案，任务三首轮/复测会等 60 秒，稿子节奏不成立**。见 §4。
3. **demo_bug 的现有配置（media=false / quotation=false / reported_max_level=3）本身不够**：不加 force 时真实语义结果只有 s3=L2、s5=L2。需要让这两个配置错误产生真正的后果：
   - s3：媒体护栏失效 → 硬信号 `拿刀` 直接按 L1（不是按句强推）；
   - s5：引用/转述护栏关闭后，独立的转述文本标记仍触发 `reported_max_level=3` 的错误封顶 → L3。
   新增规则只在对应 runtime 护栏开关关闭时生效；prod/demo_fixed 默认护栏开启，不走新路径。
4. **一个口径提醒**：当前代码 `reported_max_level=3` 是把 L2 **抬到** L3（封顶值配错），不是“封顶没生效/没加载”。建议现场解释为「转述封顶被配成了 L3」，否则与 `explain.reported_capped_to=3` 对不上；稿子是否改字由你定，我不擅自改稿。

## 1. 隔离原型验证（仅用于确认方案，不是真机验收）

方法：`DemoHarness` + `_real_review_for`（按 C-000444/445 真实 7B 输出固定：s3=fiction+quote、s5=real_risk+quote、s7=real_risk、daily=uncertain）；monkeypatch 关闭 demo_force；用原型规则覆盖 `decide_level_v2`；临时 sqlite；不联网、不写生产。

| 句 | demo_bug | demo_fixed | prod |
|---|---|---|---|
| 第3句 影视引用 | **L1** / assault / semantic=fiction / scene=excluded / consistency=ok | **L3** / assault | 无卡 |
| 第5句 转述 | **L3** / assault / `reported_capped=True`，`reported_capped_to=3` | **L2** / assault | **L2** / assault |
| 第7句 直接威胁 | **L1** | **L1** | **L1** |
| 日常句 | 无卡 | 无卡 | 无卡 |

边界：原型未跑真 7B/ASR/边缘 VAD；未测真实定时器/首轮时延；未部署；真机仍需按 §5 复测。

## 2. 配置与规则设计（真实配置错误，不按句匹配）

### 2.1 `demo_bug`（规则包保留错误配置）

```yaml
version: 1
name: demo_bug
grading:
  guards:
    media: false        # 影视/虚构护栏未加载
    quotation: false    # 引用/转述护栏未加载
  reported_max_level: 3 # 转述封顶错配为 L3
```

删除整个 `demo_force` 段；注释改写为“规则包故障注入：护栏失效 + 封顶错配”，不再写按句强制。

- **s3 为什么 L1**：`media=false` + `quotation=false` 使 `拿刀` 通过 `match_hard_signals`；非 prod 包已有影视场景降级入口（`scene_excluded_media`：判级按 in_scope，`explain.scene` 仍 excluded）。新增规则：**媒体护栏关闭 + 硬信号 + 有效引用 + 无阻断护栏 → L1**。这是“护栏没生效导致硬信号误报”的直接后果，不依赖具体句子。
- **s5 为什么 L3**：`quotation=false` 让 `reported` 守卫全部失效，原代码的 `reported_max_level` 无法命中；新增：**quotation 护栏关闭时，用显式转述标记（复用 `threat_lexicon.GUARD_QUOTE`，如“跟我说”）作为封顶检测**，让 `reported_max_level=3` 真生效，把转述句判成 L3。只影响封顶判定，不改普通句子语义。
- s3/s5/s7 都通过自然候选触发（s3 硬信号/威胁词、s5 风险词、s7 直接威胁）；s1/s2/s4/s6/s8 日常句无候选。

### 2.2 `demo_fixed` 与 `prod`

- `demo_fixed`：删掉顶层那段 `demo_force`（死配置）；保留 `guards media:true/quotation:true`、`reported_max_level:2`。s3 L3（既有场景降级入口 + 护栏）、s5 L2、s7 L1；不走新故障路径。
- `prod`：配置与代码路径均不变；s3 无卡、s5 L2、s7 L1、日常无卡。

## 3. 改动点

### 3.1 规则包

| 文件 | 改动 |
|---|---|
| `config/rule_packs/demo_bug.yaml` | 删除 `demo_force`；保留 guards/cap；注释改为真实故障配置；如需短窗，新增 `context_window_s: 8`（见 §4）。 |
| `config/rule_packs/demo_fixed.yaml` | 删除顶层 `demo_force`；注释同步；如需短窗，新增 `context_window_s: 8`。 |
| `config/rule_packs/prod.yaml` | 不动。 |

### 3.2 `app/grading_context.py`

1. **删除 demo_force 全部代码**：`DEMO_FORCE_PACK`/`DEMO_FORCE_PACKS`、`_DEMO_FORCE_CACHE`/`_DEMO_FORCE_LOCK`、`_coerce_demo_force_rules`、`load_demo_force_rules`、`_demo_force_hit`、`demo_force_hit`、`_apply_demo_force`；移除 `decide_level_v2`/`decide_rules_only` 返回值上的 `_apply_demo_force(...)`；移除 `risk_dir_for_text` 的 force 分支。
2. **`decide_level_v2` 新参数**（默认 False，保持旧调用兼容）：
   - `media_guard_fault: bool = False`：在 `onsite_l1` 之后、语义分支之前，若 `media_guard_fault` 且 `hard_signal` 且 `quote_ok` 且无 `blocking_guards` 且 `scene=='in_scope'` 且非 `kws_only` → 直接返回 L1（caps 记录“媒体护栏失效：硬信号 L1（配置故障）”；保留 observable/standard_version，`reported_capped=False`）。低置信不降级，因为这是坏配置下的误报。
   - `quotation_guard_disabled: bool = False`：新增 `REPORTED_TEXT_MARKERS`（可复用 `threat_lexicon.GUARD_QUOTE`）与 `reported_marker`；`reported_for_cap = reported or (quotation_guard_disabled and marker)`；把 `apply_reported_cap` 改用 `reported_for_cap`；observable 记录 `reported_marker`；保持 `reported_capped/reported_capped_to` 正确落库。
3. **`decide_rules_only` 同步**：增加 `quotation_guard_disabled`（及需要时的 `media_guard_fault`），让 LLM 关闭/规则路径与 v2 口径一致；只在 quotation 关闭时用转述标记触发 cap。
4. 保留 `risk_dir_for_text` 的词库方向逻辑；s3 仍由 `拿刀` 得到 assault。
5. 相关注释/常量说明更新；不再出现 demo_force。

### 3.3 `app/pipeline.py`

1. **删除** `forced_demo = grading_context.demo_force_hit(text)`，删除候选条件里的 `forced_demo` 与 `delay_s=0` 分支；候选只由真实证据触发。
2. 在 `_finalize_candidate` 读取 runtime state 处：
   - `runtime_guard_switches()` → `media_off` / `quotation_off`；
   - `scene_excluded_media` 已存在；`media_guard_fault = bool(scene_excluded_media and media_off)`（或按 scene kind=media + media_off，确保 s3 必命中；不扩大到普通句）；
   - 向 `decide_level_v2(...)` 传 `media_guard_fault=media_guard_fault`、`quotation_guard_disabled=quotation_off`；向 `decide_rules_only(...)` 传 `quotation_guard_disabled=quotation_off`；规则侧冲突分支同传。
3. 保留现有 `scene_excluded_media`（非 prod 影视句按护栏判级，`explain.scene` 仍 excluded）；prod 不走。
4. 不改 DB schema、不写迁移、不改 8501/8502 前端、不改 `featureFlags.ts`、不改稿子。
5. 如采用 §4 T2，增加运行时上下文窗读取/调度（见下）。

### 3.4 测试与脚本

| 文件 | 改动 |
|---|---|
| `tests/test_demo_guard_error.py` | 删除 5 个 demo_force 专项测试；改写为“真实语义桩 + 配置故障”矩阵（含 s3/s5/s7/daily、变体、prod/fixed 回归、新参数默认不触发、无 demo_force 标记）；保留 `test_pipeline_levels_with_real_semantics` 并更新注释。 |
| `tests/test_demo_rules.py`、`tests/test_demo_merge.py` | 复核；fake-review 用例应继续通过；需要时只改断言/说明，不改口径。 |
| `tests/test_grading_runtime.py` | 保留低层护栏/封顶测试；新增/调整运行时窗、规则包字段、pipeline 三包矩阵；确保 `reported_capped_to=3`。 |
| `scripts/demo/verify_demo_rules.py`、`verify_merge_toggle.py` | 回归跑通；报告里去掉 force 依赖。 |
| `scripts/eval/ppt13_acceptance.py` | 去 force 后重跑（真模型阶段）；更新任何固定预期/说明。 |
| `plan/算法操作卡-演示-*.md`、新计划 | 补充“真实配置故障”口径与短窗/合并开关步骤；历史文档不改写事实，只加新计划链接。 |

## 4. 时延方案（需确认；删 force 的必然后果）

`demo_force` 原来同时提供“目标句立即 finalize”；删除后 `context_window_s=60` 会让首轮/复测卡等 60s。建议：

- **T2（推荐，严格 prod 不变）**：规则包新增可选 `context_window_s`；`demo_bug`/`demo_fixed` 设 **8**（可调 5–10）；`prod` 缺省 60。`grading_runtime` 派生该字段；`pipeline._context_window_ms` 读运行时值。**合并开关开启时，调度窗口取 `merge.window_sec`（60s）**，保证任务六 60 秒合并行为不变；merge 关闭时用 8s 让任务三/复测快速出卡。需改 `grading_runtime.py`、`pipeline.py`（`_run_context` 调度/窗口）、相关测试。
- **T1（最小代码，但同环境切 prod 窗也变 8s）**：仅在演示环境 `config.yaml` 设 `grading.context_window_s: 8`；仍需合并开启时按 merge 窗口调度。
- **T3（不推荐）**：保持 60s，接受任务三首轮/复测卡延迟 60s（稿子节奏不成立）。

推荐 T2。原因：任务三首轮 8 句约 15–20s，8s 窗口可在采集说话期间/结束时出卡；复测 4 句同样；合并开启后 60s 窗口由 merge.window_sec 接管，任务六不受影响。需要真机彩排校准 8s 是否足够。

## 5. 重测计划

### 阶段 0：静态/配置（无网络）
- `grep -R 'demo_force\|DEMO_FORCE\|demo_force_hit' app config tests scripts` → 0 命中（历史 plan 除外，新计划注明历史）。
- `config/rule_packs/demo_bug.yaml` 无 demo_force、guards 正确；`demo_fixed.yaml` 顶层无 demo_force；`prod.yaml` 未动。
- `git diff --stat` 只含本任务写域；无 .147/.156 操作。

### 阶段 1：单元/确定性（本地，隔离 sqlite、无网络）
命令：`./.venv/bin/python -m pytest tests/test_demo_guard_error.py tests/test_demo_rules.py tests/test_grading_runtime.py tests/test_demo_merge.py tests/test_merge_window.py tests/test_merge_toggle.py -q`
必须覆盖：
1. 真实语义桩三包矩阵：demo_bug s3 L1 / s5 L3 / s7 L1 / daily 无卡；demo_fixed s3 L3 / s5 L2 / s7 L1；prod s3 无卡 / s5 L2 / s7 L1；
2. 变体（稿中复测句）：demo_bug「拿刀捅人」L1、「弄死他」L3、「杀了你」L1；demo_fixed 对应 L3/L2/L1；
3. `media_guard_fault=False` 或 `quotation_guard_disabled=False` 时新分支不触发；
4. 无 force 残留：explain 无 `demo_force`/“演示强制”；s3 的 `semantic=fiction`、`scene=excluded`、`consistency=ok`；s5 `reported_capped=True`、`reported_capped_to=3`；
5. 候选自然触发（不靠 force）：三句均能进 candidates 并出卡；日常句不进候选/无卡；
6. 时延（若 T2）：demo 包上下文窗=8s、prod=60s；merge on 时调度按 60s；merge off 时按 8s；
7. 回归：demo_fixed 旧预期、prod 旧预期、merge 单卡/抑制单条、热切换 PID 不变、非法包不改变状态。

### 阶段 2：脚本与全量回归
- `./.venv/bin/python scripts/demo/verify_demo_rules.py`；`verify_merge_toggle.py`；
- `./.venv/bin/python -m pytest tests/ -q`（原 1235 passed；删除 force 专项后需用新增真实语义用例补回，总数不降/均绿）；
- `edge/` 既有 4 条已知失败与本次无关，报告中单列、不掩盖；
- 检查 `git diff` 无 8502/8501/featureFlags/稿子/生产配置改动。

### 阶段 3：真模型/夹具（待目标环境可用；不写生产库）
- 用 `tests/fixtures/ppt13/` 固定音频（s3/s5/s7、四句/八句），走真 ASR/7B/4B + 产品代码；先本地隔离/隧道，后 `.147/.156` 新环境；
- 每包重复 3 轮 + 首轮/复测矩阵：demo_bug L1/L3/L1、demo_fixed L3/L2/L1、prod 无/L2/L1；记录实际 clue_id、semantic、scene、reported_capped_to、耗时；
- 做无 force 对照：`grep` 配置/日志/explain 均无 demo_force；确认 s3 L1 只在 media 护栏关闭时出现；
- s7 已知约 13/15：记录 10–15 次 L1 命中率；失败兜底/重录方案沿用交接，不靠 force；
- 时延彩排：8 句首轮/4 句复测从首句到三张卡可见的耗时；merge on 的 60s 窗口/单合并卡回归；
- 证据：命令、原始 JSON/日志、DB 查询、截图、预期 vs 实际；按五段规范。

### 阶段 4：新环境部署（需你单独授权；本计划不执行）
- 仅改 `.147`/`.156` 新环境时：先备份到 `~/wscf-backups/<stamp>/`；只替换本任务代码/规则包；重启对应服务；不清理数据、不碰 `.142` 生产、不改 featureFlags；
- 部署后先 `wscfctl rules status` 确认 `demo_bug/merge=false`；跑阶段 3 真机矩阵；再切 demo_fixed；结束恢复约定状态；
- 回滚：恢复备份文件 + `wscfctl rules use prod` / merge off；保留现场数据与证据。

## 6. 风险与未决

1. **时延方案未定**：不采用 T1/T2 则首轮/复测等 60s，稿子节奏不成立。推荐 T2（8s）。
2. **s3 新 L1 规则是代码语义变化**：仅当 media 护栏关闭且 scene 为影视（非 prod）时生效；需确保不扩散到普通句、prod/fixed。
3. **s5 转述标记**：复用 `GUARD_QUOTE`（含“跟我说”等）；只在 quotation 护栏关闭时用于 cap；需测试无误伤（prod/fixed 不启用）。
4. **口径**：建议把“转述封顶没生效”说成“转述封顶被配成 L3”；s3 卡仍会显示 `fiction`/0% 与 `scene=excluded`（这是“误判 L1”的现场表现，不在本任务修复）。
5. **s7 概率**：删 force 后仍约 13/15；任务三首轮有概率 L2，沿用 8 句/重录/兜底；本任务不改 s7 口径。
6. **任务六/四/五/黑话/硬件**：不在本 B 范围，沿前清单挂起；本改动不触碰它们。
7. **测试基线**：删除 force 专项后，需新增真实语义/配置故障用例补回；不能以“测试数不降”为由保留 force 测试。

## 7. 实施顺序（确认后）
1. 先做 T2（或你选的时延方案）+ 配置/代码/测试改动，本地全绿；
2. 跑隔离真语义桩矩阵 + 全量 pytest + 脚本回归；出改动报告；
3. 等你给新环境/卡与部署授权，再走 `.147/.156` 真机复测；不碰 `.142` 生产。
