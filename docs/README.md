# 技术文档索引

本目录存放 WSCF（监所多模态预警系统）的全部工程与技术文档。

> **拓扑口径**：2026-12-05 起中心迁至 wscf-node(.156)、判断+LLM 在 xb(.142)。文档中若出现旧地址/旧拓扑（.142 作中心、.164 作边缘），以 [deployment.md](deployment.md) §0 为准；旧文保留便于追溯，随清理批次逐步更新。
> **数据库口径**：唯一 PostgreSQL（.156），不使用达梦；SQLite 已归档；见 [pg-only-migration.md](pg-only-migration.md)。
> **判级口径**：以 [grading-model.md](grading-model.md)（v3）为准；演示按 [demo-flow.md](demo-flow.md) 案例回放执行。
根目录 `README.md` 为项目总览；本文件是技术文档索引。

## 文档地图

| 文档 | 内容 | 主要读者 | 状态 |
|---|---|---|---|
| [requirements.md](requirements.md) | 原始需求文本（技术方案 V3.2 摘录），仅作背景 | 全员 | 参考 |
| [architecture.md](architecture.md) | 系统边界、部署拓扑、组件职责、数据流、分级定义；**§3 拓扑按 2026-12-06 更新，§8 为判级 v3 应用流** | 全员 | 已更新 |
| [capability-boundary.md](capability-boundary.md) | **每层处理什么/条件/输出/不做什么 + 已实现/未实现 + 实测边界**；传感器已删除 | 全员 | 已更新 |
| [tech-stack.md](tech-stack.md) | 技术选型表、运行环境、资源预算、MVP 与正式版差异；节点/传感器已按实际更新 | 研发 / 评审 | 已更新 |
| [api-contract.md](api-contract.md) | 事件契约、18 个 REST 接口、WebSocket、错误码、作息/留档接口 | 研发 | 已定稿 |
| [data-model.md](data-model.md) | 表结构 DDL（SQLite 原稿 + PG 权威 DDL scripts/pg/schema_core.sql，14 表）；**2026-12-06 增判级 v3 字段规划** | 研发 | 已更新（PG 已落地） |
| [models.md](models.md) | 模型清单：来源、体积、许可、输入规格、替换路径 | 研发 / 交接 | 已定稿 |
| [llm-model-selection.md](llm-model-selection.md) | 主模型现状/为什么不是4个代理/换模型路线与候选 | 技术 / 评审 | 已定稿 |
| [auth-design.md](auth-design.md) | 账号体系与鉴权：三角色权限矩阵、首次绑定、短信方案难度 | 技术 / 评审 | 待评审 |
| [keywords.md](keywords.md) | 关键词词表：233 条、L1/L2 等级、召回与误报实测、扩词方法 | 算法 / 研发 | 已实测 |
| [grading-model.md](grading-model.md) | **分级研判模型 v3**：快慢路径、上下文窗口、七因子权重、阈值/封顶、呈现与演示要求；§10.5 为实现状态 | 全员 | v3 已实现（P3/P4/P5；P0b 待做） |
| [emotion-policy.md](emotion-policy.md) | 情绪证据策略：白名单、矛盾抑制、默认不定级（演示模式例外见 demo-mode.md） | 算法 / 评审 | 已定稿 |
| [emotion-baseline.md](emotion-baseline.md) | 个人语音基线偏离（M1 离线）：特征/门控/基线/评分、阈值与已知局限、M2 接入建议 | 算法 / 研发 | M1 已验证 |
| [emotion-baseline-pilot.md](emotion-baseline-pilot.md) | 情绪基线试点结论：数据、11/14 结果、能力边界与上线形态（归档） | 算法 / 研发 | 试点归档 |
| [emotion-baseline-integration.md](emotion-baseline-integration.md) | 情绪模块替换：基线偏离接入 pipeline、持久化、判级参与与双端展示契约 | 算法 / 后端 / 前端 | 已上线 |
| [emotion-demo.md](emotion-demo.md) | 本机录音 Demo：录基线 → 测试四维偏离/情绪倾向（不需要中心机） | 研发 / 售前 | 已实测 |
| [aed-evaluation.md](aed-evaluation.md) | 声学事件评测：CED vs PANNs、32kHz 预处理坑、类别映射 | 算法 / 评审 | 已完成 |
| [deployment.md](deployment.md) | 硬件清单、环境准备、安装与启动、配置项、自检；**§0 为 2026-12-05 迁移后实际拓扑，§8 为 portal/音频回听部署与 v3 切换** | 实施 / 运维 | 已更新（§0/§8） |
| [pg-only-migration.md](pg-only-migration.md) | **唯一 PostgreSQL 迁移**：不用达梦、去 SQLite、PG 在 .156/应用在 .142、分期/校验/回滚；**P1~P4 已完成，SQLite 已归档** | 后端 / 运维 | 已完成 |
| [server-baseline.md](server-baseline.md) | 中心服务器实际交付状态、安全基线、运维手册、回滚点 | 运维 / 交接 | 已交付 |
| [deploy-workflow.md](deploy-workflow.md) | 本地到服务器的分发流程（git bundle）、版本校验、回滚 | 研发 / 实施 | 已定稿 |
| [edge-deployment.md](edge-deployment.md) | 边缘服务安装与配置（含两级回传协议） | 实施 | 已定稿 |
| [edge-baseline.md](edge-baseline.md) | 边缘处理器实际交付状态与验证结果 | 运维 / 交接 | 已交付 |
| [edge-performance.md](edge-performance.md) | 边缘性能实测与丢音频修复记录（队列+推理线程） | 运维 / 研发 | 已更新 |
| [node-integration.md](node-integration.md) | 感知节点接入协议：PCM 格式、两级回传、固件清单、验收用例 | 硬件 / 研发 | 接口已就绪 |
| [runbook.md](runbook.md) | 运维手册：启动顺序、日志、已知问题排查 | 运维 | 已定稿 |
| [usage.md](usage.md) | 使用手册：前置检查、API 调用、看板操作 | 研发 / 值班 | 已定稿 |
| [manual-walkthrough.md](manual-walkthrough.md) | 手动逐跳驱动全链路（原始 curl、返回、排查） | 研发 / 实施 | 已定稿 |
| [demo-flow.md](demo-flow.md) | 音频检测演示脚本 + **案例回放演示（v3 已实现：案例种子/后台演示案例页/规则只读页，3 分钟流程 + 仅新线索开关）** | 售前 / 研发 | 已更新 |
| [push-design.md](push-design.md) | 分级推送与安卓端设计（5 角色、签收升级） | 技术 / 评审 | 已实现 |
| [app-structure.md](app-structure.md) | 中心服务代码结构：模块职责、LangGraph 数据流、判级 v3 模块（grading_context/slang_matcher）、portal 与边缘 clips 接口 | 研发 | 已更新（v3/P3~P5） |
| [boundary-test-plan.md](boundary-test-plan.md) | 边界测试清单（含真实录音 28 条） | 测试 | 已执行 |
| [verification.md](verification.md) | 测试矩阵、自动化测试套件、性能验收、演示检查表 | 测试 / 甲方 | 持续更新 |
| [health-check.md](health-check.md) | **全栈健康检查**：网络/中心/边缘/节点/端到端一条命令 | 运维 / 值班 | 已上线 |
| [demo-mode.md](demo-mode.md) | **演示分级重构 + 三栏大屏（8600）**：L1/L2 新规则、边缘全量上报 | 演示 / 研发 | 已上线 |
| [test-plan-2026-11-26.md](test-plan-2026-11-26.md) | 2026-11-26 测试清单 | 测试 | 已执行 |
| [dialect-support.md](dialect-support.md) | 方言支持评估（初版） | 技术 / 产品 | 已实测 |
| [dialect-eval-report.md](dialect-eval-report.md) | 方言多方案评测报告（权威版） | 技术 / 产品 | 已完成 |
| [slang-library.md](slang-library.md) | 黑话词库维护页（录入/场景/索引升级） | 值班 / 研发 | 已上线 |
| [performance-tuning.md](performance-tuning.md) | sudo 性能调优（vLLM 并发/绑核）与实测 1.07s | 运维 | 已执行 |
| [review-response-2026-11-27.md](review-response-2026-11-27.md) | 外部审查报告逐条回应与修复证据 | 技术 / 评审 | 已完成 |
| [version-control.md](version-control.md) | Git + SVN 并存方案（只读镜像、回档） | 全员 | 已部署 |
| [portal.md](portal.md) | 前后端分离监所管理 Portal：8501 后台 + 8502 大屏 + PostgreSQL；P3 线索卡/筛选、P4 音频回听、P5 演示案例/黑话规则页，部署/运维 | 研发 / 运维 | 已上线（P3/P4/P5） |
| [svn-collaboration.md](svn-collaboration.md) | **SVN 协作**：账号/权限矩阵/分支工作流/合并到 git/安全限制 | 组员与维护者 | 2026-12-06 |
| [frontend-handover.md](frontend-handover.md) | **前端交接**：代码地图/P3-P5 页面/HTTP 轮询与 SSE 说明/静态 IP 与 token/构建部署/常见坑/交接清单 | 前端接手人 | 2026-12-06 |
| [portal-api.md](portal-api.md) | Portal REST 契约：模型状态、狱警/监区/犯人/设备、大屏 state/read | 研发 | 已定稿 |
| [changelog.md](changelog.md) | 变更记录 | 全员 | 持续更新 |
| [roadmap.md](roadmap.md) | 阶段划分、交付物、退出条件、里程碑、风险登记 | 管理 / 研发 | 已定稿 |
| [adr/](adr/README.md) | 架构决策记录（10 篇，含取代关系） | 技术 / 评审 | 持续更新 |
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

## 归档

历史汇报稿位于 [_archive/](_archive/)，已被本文档树取代，不作实现依据。

## 文档约定

1. 每份文档首部标注状态、版本、更新日期、责任人。
2. 接口与数据结构以 `api-contract.md`、`data-model.md` 为准，其他文档只引用不复制。
3. 任何技术选型变更必须新增或修订 ADR，不得只改 `tech-stack.md`。
4. 验收条目使用可勾选列表，状态以 `verification.md` 为准。
5. 术语统一：感知节点、边缘盒、中心；线索分 L1 / L2；置信度分高 / 中 / 低。

## 术语表

| 术语 | 含义 |
|---|---|
| 感知节点 | 佩戴式采集终端，只做阈值触发与上报，不做识别 |
| 边缘盒 | 监区侧识别设备，做关键词与声学事件两路识别、去重、交叉、缓存 |
| 中心 | 指挥所侧服务器，做整句转写、语义研判、分级、台账、规则下发 |
| 快通道 | 命中即上报路径，目标是秒级 |
| 慢通道 | 命中后续传长片段，用于事后研判与举证，分钟级 |
| L1 / L2 | 线索三级：声光弹窗视频 / 复核队列 / 仅统计 |
| 线索 | 系统交给民警复核的结构化记录，不等同于告警 |
| 告警 | 线索中达到 L1、需立即推送的那一档 |
| 豁免 | 值班人员对指定节点下发的静音指令 |
