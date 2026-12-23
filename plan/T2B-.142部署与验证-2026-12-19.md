# T2/B 部署到 .142 与舞台前验证 · 2026-12-19 12:35

## 部署
- 提交：`295f141`（T2 + 去 demo_force）
- 文件：`app/grading_context.py`、`app/grading_runtime.py`、`app/pipeline.py`、`config/rule_packs/demo_bug.yaml`、`demo_fixed.yaml`
- 备份：`/home/xb/wscf-backups/t2b-1231`
- 重启：`wscf-svc-grading`，health OK
- `.156` 边缘未动；`.147` 未动；生产数据未清理

## 生产 TTS 验证
| 场景 | 结果 |
|---|---|
| demo_bug s3 | L1（C-000460） |
| demo_bug s5 | L3（C-000461） |
| demo_bug s7 | L1（C-000459） |
| demo_fixed s3 | L3（C-000463） |
| demo_fixed s5 | L2（C-000464） |
| demo_fixed s7 | L1（C-000462） |
| merge full 8 句 | 1 张 L1 合并卡（C-000470），merged_from 15，单条 suppressed |

- 8s 窗口：实际约 4–8 秒出卡（T2 生效）；
- merge on 仍按 60s 窗口，等约 70s 出卡。

## 演示前状态
- `rule_pack=demo_bug`
- `merge_enabled=false`
- 采集未暂停；8501/8502 正常

## 仍需注意
- s7 单句 L1 有概率波动，现场用连续 8 句；
- s3 卡仍显示 fiction/0%/场景外（前端标签未改）；
- 转述台词建议说“封顶值错配为 L3”，不要说“封顶没生效”。
