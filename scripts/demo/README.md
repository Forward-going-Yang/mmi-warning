# scripts/demo · 演示规则/合并验收脚本（AI-QA）

> 合同：`plan/演示规则热重载-总计划-2026-12-17.md` §1.5/§4；
> 任务书：`plan/AI-QA-演示规则验收-任务书-2026-12-17.md`。

三个脚本 + 相关 pytest，用「文本注入」代替真人录音，在**本机离线**证明：

1. 坏规则包 `demo_bug` → 第 3 句错报 L1、第 5 句漏报 L3（错误结果可复现）；
2. 好规则包 `demo_fixed` → 第 3 句 L3、第 5 句 L2（修复生效），直接威胁仍 L1；
3. 规则包/合并开关都是**进程内热切换**（<1s 生效，PID/进程启动时刻不变，不重启）；
4. `merge off` 不出合并卡，`merge on` 多句窗口出合并卡 L2；
5. 非法规则包被拒绝且保留旧状态。
6. 2026-12-19 起：`demo_bug` 不再用 `demo_force` 按句强制，改为真实护栏/封顶配置故障；
   `demo_bug`/`demo_fixed` 的 `context_window_s=8`（T2），`prod` 保持 60s，merge on 仍按 60s。
(见 `plan/去demo_force-真实配置故障-改动点与重测计划-2026-12-19.md` 与本目录 `verify_real_semantics.py`)。

## 运行

```bash
# 验收规则包（坏包 -> 好包）
./.venv/bin/python scripts/demo/verify_demo_rules.py

# 只验一个包
./.venv/bin/python scripts/demo/verify_demo_rules.py --pack demo_bug

# 验收合并开关
./.venv/bin/python scripts/demo/verify_merge_toggle.py

# 去 demo_force 后的真实语义矩阵（隔离桩；三包 × 7 句 + T2 窗口）
./.venv/bin/python scripts/demo/verify_real_semantics.py

# pytest（同一条离线链路，供 CI/回归）
./.venv/bin/python -m pytest tests/test_demo_rules.py tests/test_demo_merge.py -q
```

退出码：`0` 全部 PASS；`1` 存在 FAIL；`2` 参数/环境错误（如 AI-3 运行时 `app/grading_runtime.py` 未交付）。

## 数据与证据（不清理）

- 每次运行自动建 `data/demo_verify/<YYYYmmdd-HHMMSS>/`：
  - `wscf.db`：本次运行落库的真实线索（报告里的 `clue_id` 就是它的主键）；
  - `verify_demo_rules.json` / `verify_merge_toggle.json`：逐句期望/实际、clue_id、
    risk_dir、active_rule_pack、merged_from、切换耗时、PID/starttime；
  - `grading_runtime.yaml`：本次验收隔离的运行时状态文件（不影响仓库 `var/`）；
- 运行数据**不删除**（用户要求测试数据保留）；需要新基线时用 `--run-dir` 指定新目录。

## 判定口径（避免误读）

- 离线链路只桩「LLM 的语义输出」（按句固定 review），**判级/护栏/规则包/合并逻辑
  全部走产品代码**（`app.pipeline` / `app.grading_context` / `app.threat_runtime`）；
- 慢路径 `finalize` 由脚本显式触发（不 sleep、不依赖定时器），因此结果确定、可重复；
- “PID 不变”断言包含 `<pid, /proc/<pid>/stat starttime>` 与 `app.grading_runtime`
  模块对象身份：三者任一变化都视为疑似重启；
- 本机离线验收**不碰生产**（不连 8501/8502、不写 `.142/.156`）；演示现场的
  灰度/真机验收由操作卡中的 `wscfctl` 命令与人工观察完成。
- 隔离真语义矩阵只桩 7B/4B 的语义输出，不代表真机 7B 波动；真机验收仍需在新环境用
  `tests/fixtures/ppt13/` 与连续 8 句彩排（见验收报告 §迁移/复测清单）。

## 与产品写域的关系

本目录只依赖 AI-3 的运行时合同（`app/grading_runtime.py`、`config/rule_packs/*`、
`GET/POST /v1/admin/grading-state`），不修改产品代码；AI-QA 写域为 `scripts/demo/*`、
`tests/test_demo_rules.py`、`tests/test_demo_merge.py`。
