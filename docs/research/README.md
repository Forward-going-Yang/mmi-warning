# 调研资料

本目录存放支撑设计决策的领域调研材料，**不作为实现依据**，接口与结构以 `docs/` 正文为准。

| 文件 | 内容 | 被引用于 |
|---|---|---|
| domain-psych-监狱自杀自伤伤人傾向研判调研.md | 自杀/自伤/伤人风险的评估维度（C-SSRS、HCR-20）、黑话特征、公开数据源、合规护栏 | [../verification.md](../verification.md) §4、[../architecture.md](../architecture.md) §6 |
| [suicide-corpus-lexicon-review.md](suicide-corpus-lexicon-review.md) | 公开自杀文本语料对词库的价值评估（已采纳 10 个词/录音稿） | [../keywords.md](../keywords.md)、[../grading-model.md](../grading-model.md) |
| [recording-script-suicide-corpus.md](recording-script-suicide-corpus.md) | 按三级重组的录音稿（1099 条真人样本抽样） | 词表/模型验证 |
| [batch-recordings-2026-11-27.md](batch-recordings-2026-11-27.md) | **真实录音批量测试**：28 个边界样本的边缘识别 + 中心研判结果与问题清单（附 CSV） | [../keywords.md](../keywords.md)、[../grading-model.md](../grading-model.md) |

引用原则：调研结论进入实现前，必须转化为可判定规则或提示词约束，并写入 `docs/verification.md` 的验证项。
