# 贡献指南

## 1. 目录约定

```
README.md              原始需求输入，不作为工程文档
CONTRIBUTING.md        本文件
Makefile               常用任务入口
docs/                  全部技术与工程文档
docs/adr/              架构决策记录
app/                   中心服务与看板
edge/                  边缘识别服务
firmware/              节点固件
demo-inputs/           演示样例、音频生成、注入脚本
models/                离线模型权重（不入库）
data/                  运行时数据（不入库）
config/                词表与阈值
tests/                 自动化测试
```

## 2. 分支与提交

| 项 | 约定 |
|---|---|
| 主干 | `main`，始终可运行 |
| 分支 | `feat/<模块>-<摘要>`、`fix/<模块>-<摘要>`、`docs/<摘要>` |
| 提交信息 | `<type>(<scope>): <subject>`，type 取 feat / fix / docs / refactor / test / chore |
| 单次提交 | 只做一件事，不混入格式化差异 |
| 合并 | 需自测通过并更新对应文档 |

示例：

```
feat(pipeline): add three-reviewer vote node
fix(edge): correct kws sample rate to 16k
docs(api): add raw_ref field description
```

## 3. 文档规则

1. 涉及接口或数据结构的改动，必须同步更新 `docs/api-contract.md` 或 `docs/data-model.md`。
2. 涉及技术选型变更，必须新增 ADR，不得只改 `docs/tech-stack.md`。
3. 涉及验收标准变化，必须同步更新 `docs/verification.md`。
4. 文档首部保留「状态 / 版本 / 更新 / 责任人」四行。
5. 文档正文不写营销话术，不写「能说明什么」「打动客户」一类表述。

## 4. 代码规则

| 项 | 约定 |
|---|---|
| Python 版本 | 3.11 |
| 格式 | ruff format，行宽 100 |
| 静态检查 | ruff check |
| 类型 | 公共函数标注类型；允许局部省略 |
| 日志 | 结构化 JSON 行，含 `ts`、`level`、`module`、`msg` |
| 异常 | 对外接口统一转换为 `docs/api-contract.md` 的错误码 |
| 配置 | 通过配置文件与环境变量注入，不硬编码地址与密钥 |
| 密钥 | 仅从环境变量读取，不入库、不入日志 |

## 5. 测试要求

| 层级 | 要求 |
|---|---|
| 单元测试 | 判级规则、证据融合、契约解析必须有覆盖 |
| 集成测试 | 注入样例集端到端跑通，级别符合预期 |
| 回归 | 修改判级或提示词后，重跑全部 21 条样例并比对结果 |

测试命令：

```bash
make test          # 单元 + 集成
make smoke         # 环境自检 C1 - C6
make demo          # 端到端演示剧本
```

## 6. 禁止事项

1. 不得将模型权重、运行时数据、密钥提交入库。
2. 不得在代码或文档中写入真实人员信息与真实音频。
3. 不得绕过 `is_conclusion=false` 护栏输出结论性判断。
4. 不得引入需要外网访问的运行时依赖。
5. 不得修改 `demo-inputs` 与 `docs` 的既有契约字段而不升版本。
