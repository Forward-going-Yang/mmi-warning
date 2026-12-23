> 2026-12-08 状态：判级 v3（`grading.mode=context`）已在 .142 启用；硬信号 9 条、L2 门槛 55、黑话 0 分注释、时间/季节不参与判级；8502 大屏已上 SSE、解释面板双模型结论、监室树、黑话注入。新中心 .147（Kylin V10 + PostgreSQL 18.7）的 portal 8501/8502 已起，但无 GPU、wscf-api 未运行、未接生产流量；生产仍为 .156 + .142。

# 技术文档索引

本目录存放 WSCF（监所多模态预警系统）的全部工程与技术文档。

> **拓扑口径**：生产为 wscf-node(.156，PostgreSQL 18.7 + portal + 边缘) 与 xb(.142，wscf-api + 7B vLLM) 两台；新中心 .147 处于迁移验证（见 [migration-plan-2026-12-08.md](migration-plan-2026-12-08.md)），不接生产流量。
> **数据库口径**：生产唯一 PostgreSQL 18.7（.156）；新中心 .147 已建同版本库；见 [pg-only-migration.md](pg-only-migration.md)。
> **判级口径**：以 [grading-model.md](grading-model.md)（v3，context 已启用）为准；演示按 [demo-flow.md](demo-flow.md) 的音频对比脚本执行，使用真实事件时间。
> **判级速查（2026-12-08）**：硬信号 9 条（救命/捅死/自杀/想死/杀人了/上吊/烧炭/遗书/约死）→ 快通道 L1；证据分 L1 ≥65 / L2 55~64 / L3 20 分及以上（不满足 L1/L2）；黑话 0 分仅注释；时间/季节不进 prompt、不打分。详见 [grading-model.md](grading-model.md)。

根目录 `README.md` 为项目总览；本文件是技术文档索引。

> **历史档案口径（2026-12-08）**：表中状态为「历史档案」的文件只在顶部保留历史记录，不代表当前实现，不作实现依据；当前实现以本索引与各现行文档为准。

## 文档地图

| 文档 | 内容 | 主要读者 | 状态 |
|---|---|---|---|
| [requirements.md](requirements.md) | 原始需求文本（技术方案 V3.2 摘录），仅作背景 | 全员 | 参考（背景） |
| [tech-stack-oop.md](tech-stack-oop.md) | **新读者入口**：5 个模块/角色、数据契约、调用链、代码阅读顺序（不是类图） | 新加入的技术人员 | 2026-12-08 |
| [multilevel-grading.md](multilevel-grading.md) | 多级判断规则：因子/权重/阈值/委员会/B兜底，含流程图 | 全员 | 2026-12-08 |
| [architecture.md](architecture.md) | 系统边界、部署拓扑、组件职责、数据流、分级定义；§3 拓扑、§7.1 Portal（SSE/监室树/解释面板）、§8 判级 v3 应用流 | 全员 | 已更新（2026-12-08） |
| [capability-boundary.md](capability-boundary.md) | **每层处理什么/条件/输出/不做什么 + 已实现/未实现 + 实测边界**；传感器已删除 | 全员 | 已更新 |
| [tech-stack.md](tech-stack.md) | 当前技术栈：三台服务器/节点、中心/边缘/节点、存储、资源预算、选型理由 | 研发 / 评审 | 2026-12-08 已更新 |
| [api-contract.md](api-contract.md) | 事件契约、REST 接口、SSE / WebSocket、错误码、作息/留档接口 | 研发 | 已定稿 |
| [data-model.md](data-model.md) | 表结构 DDL：PG 权威 DDL `scripts/pg/schema_core.sql`（core 14 表）+ portal `public` 投影；2026-12-06 增判级 v3 字段 | 研发 | 已更新（PG 已落地） |
| [models.md](models.md) | 模型清单：来源、体积、许可、输入规格、替换路径 | 研发 / 交接 | 已定稿 |
| [llm-model-selection.md](llm-model-selection.md) | 主模型现状/为什么不是4个代理/换模型路线与候选 | 技术 / 评审 | 历史档案 |
| [auth-design.md](auth-design.md) | 账号体系与鉴权：三角色权限矩阵、首次绑定、短信方案难度 | 技术 / 评审 | 待评审 |
| [keywords.md](keywords.md) | 关键词词表：248 条、L1/L2 等级、召回与误报实测、扩词方法 | 算法 / 研发 | 已实测 |
| [latency-report.md](latency-report.md) | 实时转译链路打点/延迟拆解/参数建议 | 研发/运维 | 历史档案 |
| [grading-eval-2026-12-08.md](grading-eval-2026-12-08.md) | 100 条判级评测集结果与失败样例 | 研发 | 历史档案 |
| [migration-plan-2026-12-08.md](migration-plan-2026-12-08.md) | 信创迁移：Kylin V10 新中心 .147 环境现状、剩余步骤、切换与回滚 | 领导/甲方/实施 | 2026-12-08 |
| [grading-eval-final-2026-12-08.md](grading-eval-final-2026-12-08.md) | 100 条终版评测（硬信号 9 条口径）：风险召回 100%、可推送 L1/L2 90%、正常误报 4%、边界误报 0 | 研发 | 评测记录（离线，2026-12-08） |
| [verify-demo.md](verify-demo.md) | 端到端验收脚本说明（页面/健康/监室树/线索/SSE 检查） | 研发/演示 | 2026-12-08 |
| [latency-diagnosis-2026-12-08.md](latency-diagnosis-2026-12-08.md) | 延迟诊断：时钟偏差/上行排队/打点建议 | 研发/运维 | 历史档案 |
| [grading-boundaries-2026-12-07.md](grading-boundaries-2026-12-07.md) | **判级边界记录**：60 轮长剧本测试、7B/4B 失效边界、双模型修正规则 | 研发 | 历史档案 |
| [grading-model.md](grading-model.md) | **分级研判模型 v3**：快慢路径、上下文窗口、因子权重、阈值 65/55/20、封顶、双模型委员会与自动复核、呈现要求 | 全员 | v3 已上线（.142 context，2026-12-08） |
| [emotion-policy.md](emotion-policy.md) | 情绪证据策略：白名单、矛盾抑制、默认不定级（演示模式例外见 demo-mode.md） | 算法 / 评审 | 已定稿 |
| [emotion-baseline.md](emotion-baseline.md) | 个人语音基线偏离（M1 离线）：特征/门控/基线/评分、阈值与已知局限、M2 接入建议 | 算法 / 研发 | M1 已验证 |
| [emotion-baseline-pilot.md](emotion-baseline-pilot.md) | 情绪基线试点结论：数据、11/14 结果、能力边界与上线形态（归档） | 算法 / 研发 | 历史档案 |
| [emotion-baseline-integration.md](emotion-baseline-integration.md) | 情绪模块替换：基线偏离接入 pipeline、持久化、判级参与与双端展示契约 | 算法 / 后端 / 前端 | 已上线 |
| [emotion-demo.md](emotion-demo.md) | 本机录音 Demo：录基线 → 测试四维偏离/情绪倾向（不需要中心机） | 研发 / 售前 | 已实测 |
| [aed-evaluation.md](aed-evaluation.md) | 声学事件评测：CED vs PANNs、32kHz 预处理坑、类别映射 | 算法 / 评审 | 历史档案 |
| [deployment.md](deployment.md) | 硬件清单、环境准备、安装与启动、配置项、自检；§0 实际拓扑（.156/.142/.147）与判级现状、§8 portal/音频回听、§9 8501/8502 重构与 SSE | 实施 / 运维 | 已更新（2026-12-08） |
| [pg-only-migration.md](pg-only-migration.md) | **唯一 PostgreSQL**：PG 18.7 在 .156、应用在 .142、分期/校验/回滚；**P1~P4 已完成** | 后端 / 运维 | 已完成 |
| [server-baseline.md](server-baseline.md) | 中心服务器实际交付状态、安全基线、运维手册、回滚点 | 运维 / 交接 | 已交付 |
| [deploy-workflow.md](deploy-workflow.md) | 本地到服务器的分发流程（git bundle）、版本校验、回滚 | 研发 / 实施 | 已定稿 |
| [edge-deployment.md](edge-deployment.md) | 边缘服务安装与配置（含两级回传协议） | 实施 | 已定稿 |
| [edge-baseline.md](edge-baseline.md) | 边缘处理器实际交付状态与验证结果 | 运维 / 交接 | 已交付 |
| [edge-performance.md](edge-performance.md) | 边缘性能实测与丢音频修复记录（队列+推理线程） | 运维 / 研发 | 已更新 |
| [node-integration.md](node-integration.md) | 感知节点接入协议：PCM 格式、两级回传、固件清单、验收用例 | 硬件 / 研发 | 固件已联调 |
| [runbook.md](runbook.md) | 运维手册：启动顺序、日志、已知问题排查 | 运维 | 已定稿 |
| [usage.md](usage.md) | 使用手册：前置检查、API 调用、看板操作 | 研发 / 值班 | 已定稿 |
| [manual-walkthrough.md](manual-walkthrough.md) | 手动逐跳驱动全链路（原始 curl、返回、排查） | 研发 / 实施 | 已定稿 |
| [push-design.md](push-design.md) | 分级推送与安卓端设计（5 角色、签收升级） | 技术 / 评审 | 已实现 |
| [app-structure.md](app-structure.md) | 中心服务代码结构：模块职责、LangGraph 数据流、判级 v3 模块（grading_context/slang_matcher）、portal 与边缘 clips 接口 | 研发 | 已更新（v3/P3~P5） |
| [boundary-test-plan.md](boundary-test-plan.md) | 边界测试清单（含真实录音 28 条） | 测试 | 历史档案 |
| [verification.md](verification.md) | 测试矩阵、自动化测试套件、性能验收、演示检查表 | 测试 / 甲方 | 持续更新 |
| [health-check.md](health-check.md) | **全栈健康检查**：网络/中心/边缘/节点/端到端一条命令 | 运维 / 值班 | 已上线 |
| [demo-mode.md](demo-mode.md) | **演示分级与三栏大屏（挂在中心 `/demo`）**：L1/L2 规则、边缘全量上报 | 演示 / 研发 | 历史档案 |
| [demo-flow.md](demo-flow.md) | 两段音频对比演示脚本（6 分钟） | 售前 / 研发 | 可用 |
| [test-plan-2026-11-26.md](test-plan-2026-11-26.md) | 2026-11-26 测试清单 | 测试 | 历史档案 |
| [dialect-support.md](dialect-support.md) | 方言支持评估（初版） | 技术 / 产品 | 历史档案 |
| [dialect-eval-report.md](dialect-eval-report.md) | 方言多方案评测报告（权威版） | 技术 / 产品 | 历史档案 |
| [slang-library.md](slang-library.md) | 黑话注入页（8501 CRUD；黑话仅注释、0 分，不参与判级） | 值班 / 研发 | 已上线 |
| [performance-tuning.md](performance-tuning.md) | sudo 性能调优（vLLM 并发/绑核）与实测 1.07s | 运维 | 已执行 |
| [review-response-2026-11-27.md](review-response-2026-11-27.md) | 外部审查报告逐条回应与修复证据 | 技术 / 评审 | 历史档案 |
| [version-control.md](version-control.md) | Git + SVN 并存方案（只读镜像、回档） | 全员 | 已部署 |
| [svn-collaboration.md](svn-collaboration.md) | **SVN 协作**：账号/权限矩阵/分支工作流/合并到 git/安全限制 | 组员与维护者 | 2026-12-06 |
| [redesign-8501-8502.md](redesign-8501-8502.md) | **8501/8502 重构**：页面结构/监室树/SSE/解释面板双模型/黑话注入与同步/验收 | 前端与产品 | 2026-12-08 更新 |
| [frontend-handover.md](frontend-handover.md) | **前端交接**：代码地图/P3-P5 页面/HTTP 轮询与 SSE 说明/静态 IP 与 token/构建部署/常见坑/交接清单 | 前端接手人 | 2026-12-08 |
| [portal.md](portal.md) | Portal 架构/部署/运维：8501 后台（模型/声线基准/黑话注入/管理）+ 8502 大屏（监室树/SSE/解释面板）+ PostgreSQL | 研发 / 运维 | 已上线（2026-12-08 更新） |
| [portal-api.md](portal-api.md) | Portal REST 契约：模型状态、狱警/监区/监室/犯人/设备、大屏 state/read、tree/cells/related、黑话 CRUD | 研发 | 已定稿（§12 为准） |
| [changelog.md](changelog.md) | 变更记录 | 全员 | 历史档案 |
| [roadmap.md](roadmap.md) | 阶段划分、交付物、退出条件、里程碑、风险登记 | 管理 / 研发 | 历史档案 |
| [adr/](adr/README.md) | 架构决策记录（11 篇，含取代关系；ADR 为历史决策，当前实现以 deployment/tech-stack 为准） | 技术 / 评审 | 历史档案 |
| [research/](research/README.md) | 领域调研 + 语料评估 + 批量测试报告 + 录音稿 | 算法 / 产品 | 参考 |
| [../CONTRIBUTING.md](../CONTRIBUTING.md) | 分支、提交、代码与文档约定 | 研发 | 已定稿 |

## ADR 列表

| 编号 | 决策 | 状态 |
|---|---|---|
| [0001](adr/0001-llm-model-and-runtime.md) | LLM 采用 Qwen2.5-7B-Instruct AWQ INT4 + vLLM | 已接受 |
| [0002](adr/0002-cpu-offload-inference.md) | ASR / 情绪 / Embedding 全部下沉 CPU | 已接受 |
| [0003](adr/0003-edge-recognition.md) | 边缘采用 sherpa-onnx KWS + YAMNet | **AED 部分被 0006 取代** |
| [0004](adr/0004-middleware-slimming.md) | 演示期中间件降级（SQLite / 本地目录 / HTTP） | 已接受 |
| [0005](adr/0005-ui-framework.md) | 值班看板采用 Streamlit | 已接受 |
| [0006](adr/0006-aed-panns-cnn14.md) | 声学事件改用 PANNs CNN14（32kHz 输入） | 已接受 |
| [0007](adr/0007-keyword-scope-and-dialect.md) | 关键词扩至 227 条 + 方言边界与直通上报 | 已接受 |
| [0008](adr/0008-emotion-evidence-policy.md) | 情绪证据白名单 + 矛盾抑制（不定级） | 已接受 |
| [0009](adr/0009-git-svn-and-write-auth.md) | Git 主 + SVN 只读镜像；写接口仅本机 | 已接受 |
| [0010](adr/0010-slang-library.md) | 黑话词库看板维护 + 场景参与检索 | 已接受 |
| [0011](adr/0011-edge-gating-streaming.md) | 边缘三分类门控与持续分片 | 已接受 |

## 归档

历史汇报稿位于 [_archive/](_archive/)，已被本文档树取代，不作实现依据。

另有以下历史记录未进主表：[three-acts.md](three-acts.md)（三幕技术流程）、[pipeline-one-pager.md](pipeline-one-pager.md)（汇报一页纸）、[scoring.md](scoring.md)（演示积分制）、[grading-boundaries-2026-12-07.md](grading-boundaries-2026-12-07.md)（边界测试记录）。这些文件顶部均有「历史档案」标注。

## 文档约定

1. 每份文档首部标注状态、版本、更新日期、责任人。
2. 接口与数据结构以 `api-contract.md`、`data-model.md` 为准，其他文档只引用不复制。
3. 任何技术选型变更必须新增或修订 ADR，不得只改 `tech-stack.md`。
4. 验收条目使用可勾选列表，状态以 `verification.md` 为准。
5. 术语统一：感知节点、边缘盒、中心；线索分 L1 / L2 / L3；置信度分高 / 中 / 低。

## 术语表

| 术语 | 含义 |
|---|---|
| 感知节点 | 佩戴式采集终端，只做阈值触发与上报，不做识别 |
| 边缘盒 | 监区侧识别设备，做关键词与声学事件两路识别、去重、交叉、缓存 |
| 中心 | 指挥所侧服务器，做整句转写、语义研判、分级、台账、规则下发 |
| 快通道 | 命中即上报路径，目标是秒级 |
| 慢通道 | 命中后续传长片段，用于事后研判与举证，分钟级 |
| L1 / L2 / L3 | 线索三级：L1 声光弹窗+联动视频 / L2 复核队列 / L3 仅统计 |
| 线索 | 系统交给民警复核的结构化记录，不等同于告警 |
| 告警 | 线索中达到 L1、需立即推送的那一档 |
| 豁免 | 值班人员对指定节点下发的静音指令 |
