# WSCF · 监所多模态预警系统

把监所里的异常声音，变成一条可被人复核的结构化线索。

三层架构：**感知节点采集 → 边缘盒识别 → 中心研判分级**。系统只出线索，不下结论，处置权始终在人。

---

## 当前状态

| 项 | 状态 |
|---|---|
| 阶段 | MVP 已部署；判级 v3（context）已在 .142 上线；P3 大屏 / P4 音频回听 / P5 黑话注入已完成 |
| 管理后台 | <http://192.168.1.156:8501>（900001 / 123456）：模型上线 + 声线基准 + 黑话注入 + 狱警/监区/监室/犯人/设备管理；开发机网关 8511 |
| 数据库 | **生产唯一 PostgreSQL 18.7** 在 `wscf-node` .156（`wscf_portal`：`core` + `public`） |
| 新中心（迁移验证） | `192.168.1.147`（Kylin V10 / 海光 C86 32C / 124G / PostgreSQL 18.7）：portal-admin:8501、portal-screen:8502 已起；**无 GPU，wscf-api 与边缘未运行，未接生产流量**；生产仍为 .156 + .142 |
| 边缘 + 数据机 | `192.168.1.156`（wscf-node，i7-12700KF / 31G）：PostgreSQL 18.7、portal-admin:8501、portal-screen:8502、portal-ingest、wscf-edge（KWS/PANNs/SenseVoice ASR/情绪）、节点接入 wscf-edge-ingest:8765、第二 vLLM Qwen3-4B:8000 |
| 判断机 | `192.168.1.142`（xb，RTX 5060 8GB）：`wscf-api:8080`（判级流水线）+ vLLM Qwen2.5-7B:8000（仅内网） |
| 大屏 | <http://192.168.1.156:8502>（左监区→监室→犯人树 + 中消息 + 右线索/筛选 + 底部解释面板：7B/4B 双模型结论 + 音频回听，免登录）；开发机网关 <http://192.168.1.177:8512> |
| 实时刷新 | 大屏 SSE：portal `GET /api/screen/stream` 代理中心 `/v1/stream`，事件 `screen.changed` → 重拉 state；断线自动回退轮询（2026-12-08） |
| 开发机 | `.177` 为开发机，网关 8511/8512/8513 手动启动；生产前端由 .156 portal 同源托管 |
| 运行环境 | Python 3.12（生产 .142 / .156）、Python 3.11（新中心 .147 venv）；PostgreSQL 18.7；systemd；大屏 SSE |
| 版本 | 本地 master / SVN trunk（2026-12-08）；.142 判级文件与 master 一致（含 `c6a80b6` 的 P0 覆盖） |
| 验证 | 中心 D-01~D-10、边缘 E-01~E-12、推送 P-01~P-08 全部通过，详见 [docs/verification.md](docs/verification.md) |
| 安卓端 | 警务通指挥中心 APK 已构建（`dist/jingwutong-zhihuizhongxin-debug.apk`，2026-11-30 版：免登录、固定值班民警身份，收 L1 通知 + 签收 + 语音播报） |
| 推送 | 5 角色分级推送、签收、60/180/300 秒三级升级链已上线 |

已经跑通的链路（判级 v3，.142 `grading.mode=context` 已启用；见 [docs/grading-model.md](docs/grading-model.md)）：

```
节点 4s 分片 → 边缘 .156：断句 + ASR + 情绪 + KWS/AED + 加密留档（7 天）
  ├─ 快路径：只落转写/情绪/声学标签 → 实时消息（不判级）
  └─ 慢路径：会话上下文（前 2 后 2 句 / 60s）+ 语义判定 + 证据分 → L1/L2/L3 → 三级判断（可复核、可播放）
```

---

## 我该看什么

按角色选入口，不用从头读。

### 非技术读者（业务方 / 决策 / 甲方）

只关心「能做什么、不能做什么、怎么判级、演示看哪里」。

| 顺序 | 文档 | 看什么 |
|---|---|---|
| 1 | [docs/requirements.md](docs/requirements.md) | 原始需求，了解设计初衷 |
| 2 | [docs/architecture.md](docs/architecture.md) §1 §2 | 系统定位与三层的职责边界（承担什么 / 明确不承担什么） |
| 3 | [docs/architecture.md](docs/architecture.md) §6 | 置信度三档、线索三级怎么定义 |
| 4 | [docs/usage.md](docs/usage.md) §4 §5 | 看板怎么看、演示怎么走 |
| 5 | [docs/tech-stack.md](docs/tech-stack.md) §6 | MVP 与正式版的差异（哪些是演示降级，别当正式架构验收） |

一句话口径：**系统给线索、给证据、给建议复核点，不给结论；一级告警音频类 8-11 秒到人眼前。**

> 判级口径以 [docs/grading-model.md](docs/grading-model.md)（v3，context 已启用）为准；演示按 [docs/demo-flow.md](docs/demo-flow.md) 的音频对比脚本执行，使用真实事件时间，不改系统时间。

### 技术读者（研发 / 评审）

| 顺序 | 文档 | 看什么 |
|---|---|---|
| 1 | [docs/architecture.md](docs/architecture.md) | 全貌：拓扑、数据流、快慢通道、约束编号 |
| 2 | [docs/tech-stack.md](docs/tech-stack.md) | 选型表、版本、资源预算 |
| 3 | [docs/api-contract.md](docs/api-contract.md) | **接口权威**：事件结构、REST、错误码、SSE |
| 4 | [docs/data-model.md](docs/data-model.md) | 表结构 DDL、留存策略 |
| 5 | [docs/app-structure.md](docs/app-structure.md) | 中心代码结构与 LangGraph 三节点图 |
| 6 | [docs/adr/](docs/adr/) | 每个关键选型的取舍。**改选型必须先加 ADR** |
| 7 | [docs/edge-deployment.md](docs/edge-deployment.md) | 边缘服务实现与配置 |

改代码前先读 [CONTRIBUTING.md](CONTRIBUTING.md)：分支、提交格式、文档同步要求。

### 接手者（运维 / 交接）

接手一台已经在跑的机器，按这个顺序。

| 顺序 | 文档 | 看什么 |
|---|---|---|
| 1 | [docs/server-baseline.md](docs/server-baseline.md) | 中心现在是什么样：服务清单、端口、GPU 独占约束、回滚点 |
| 2 | [docs/edge-baseline.md](docs/edge-baseline.md) | 边缘现在是什么样：依赖版本、网络可达性、配置、两个已知陷阱 |
| 3 | [docs/deploy-workflow.md](docs/deploy-workflow.md) | 怎么发版、怎么校验版本一致、怎么回滚 |
| 4 | [docs/runbook.md](docs/runbook.md) | **故障排查手册**：10 个已知坑的现象/原因/判断/处理/预防 |
| 5 | [docs/usage.md](docs/usage.md) §1 §2 | 启动前置条件、启动顺序、日志在哪 |

三条最常做的事：

```bash
# 看服务活着没
ssh xb 'systemctl status vllm wscf-api; nvidia-smi'
ssh wscf@192.168.1.156 'systemctl status wscf-edge wscf-edge-ingest wscf-portal-admin wscf-portal-screen'

# 重启某个服务
ssh xb 'sudo systemctl restart wscf-api'

# 看日志
ssh xb 'journalctl -u wscf-api -f'
ssh wscf@192.168.1.156 'journalctl -u wscf-edge -f'
```

---

## 资源文档从哪里获取

### 仓库里已经有的（直接读）

| 类别 | 位置 | 说明 |
|---|---|---|
| 全部工程文档 | [`docs/`](docs/) | 索引见 [docs/README.md](docs/README.md) |
| 原始需求 | [docs/requirements.md](docs/requirements.md) | 需求原文，只作背景 |
| 领域调研 | [`docs/research/`](docs/research/) | 自杀/伤人评估维度、黑话特征、公开数据源；**不作实现依据** |
| 接口与数据 | [docs/api-contract.md](docs/api-contract.md)、[docs/data-model.md](docs/data-model.md) | 唯一权威 |
| 演示素材与脚本 | [`demo-inputs/`](demo-inputs/) | 24 条样例、TTS 生成、噪声混合、注入器、演示剧本 |
| 关键词词表 | `config/keywords.zh.txt` | **248 条**中文关键词（分 6 类），拼音 token 格式，见 [docs/keywords.md](docs/keywords.md) |
| 依赖清单 | `requirements.txt`、`requirements-edge.txt` | 版本与线上实测一致 |
| 历史汇报稿 | [`docs/_archive/`](docs/_archive/) | 已被取代，**不要当依据** |

### 关键词/词表路径（按用途）

| 用途 | 路径 | 说明 |
|---|---|---|
| **中心硬信号（L1 快通道）** | app/config.py 的 grading.hard_signals | 当前 5 条：救命/捅死/自杀/想死/杀人了/上吊/烧炭/遗书/约死；生产可被 config/config.yaml 覆盖（当前未覆盖） |
| **边缘 KWS 词表** | config/keywords.zh.txt + config/keywords.levels.tsv | 248 条，拼音 token 格式；说明见 docs/keywords.md；KWS 词表不等于中心硬信号 |
| **软风险词（+5 分）** | app/grading.py 的 DANGER_PATTERNS | 不是硬信号，不能单独定级 |
| **黑话语料（仅注释 0 分）** | config/slang_terms.json | 后台“黑话注入”可改；只显示注释，不参与判级 |

### 仓库里没有的（需要单独下载）

| 资源 | 大小 | 位置 | 获取方式 |
|---|---|---|---|
| 中心模型（LLM/ASR/情绪/向量） | 约 12 GB | 中心 `~/wscf/models/` | 见 [docs/models.md](docs/models.md)：来源、下载命令、换源方案、验证证据 |
| 边缘模型（KWS/AED） | 约 579 MB | 边缘 `~/wscf/models/` | 同上；实测由中心打包传输并校验 sha256 |
| Python 虚拟环境 | - | 中心 `~/wscf/.venv` | 见 [docs/deployment.md](docs/deployment.md) §2 |
| 运行期数据 | - | 两台 `~/wscf/data/` | 运行时生成（PostgreSQL 数据、加密片段） |
| 运行期配置 | - | 中心 `config/config.yaml`、边缘 `edge.yaml` | 从对应 `.example` 复制后按现场改；**已 gitignore** |
| 密钥 | - | 边缘 `~/.config/wscf/edge.env` | 生成方式见 [docs/edge-baseline.md](docs/edge-baseline.md) §6 |

> 模型权重、`.venv`、`data/`、`logs/`、运行期配置全部在 `.gitignore` 里，不进版本库。换机器时按 `docs/models.md` 重新下载，不要指望从仓库克隆出来。

### 外部依赖的镜像现状（血泪经验）

| 用途 | 可用 | 不可用 |
|---|---|---|
| Python 包 | USTC（中心）、清华源（边缘） | 阿里云 pypi：边缘机下载会卡死 |
| 模型下载 | ModelScope（约 6 MB/s） | hf-mirror 被限速到 0.6 MB/s |
| GitHub Release | `mirrors.ustc.edu.cn/github-release/` | github.com 直连、ghproxy 系列 |
| AUR | — | 两台机器均不可达 |

细节见 [docs/runbook.md](docs/runbook.md) §3。

---

## 快速开始

### 我只想演示

```bash
# 1. 确认中心服务活着
ssh xb 'curl -s http://127.0.0.1:8080/v1/health'
# 期望 llm/asr/emotion/vector/db 全为 true

# 2. 打开后台 / 大屏（.156）
#    http://192.168.1.156:8501   （管理后台，900001/123456；模型/声线基准/黑话注入/管理 等页面）
#    http://192.168.1.156:8502   （大屏，免登录；点线索卡 ▶ 可回听音频）

# 3. 注入一条样例
curl -s -X POST http://192.168.1.142:8080/v1/ingest \
  -H 'Content-Type: application/json' \
  -d '{"type":"text","text":"我不想活了，今晚就跳下去","node_id":"cell-07-bed-01"}'
# 期望返回 level=1, confidence=high, risk_dir=suicide
```

完整演示剧本见 [docs/usage.md](docs/usage.md) §5 与 [`demo-inputs/README.md`](demo-inputs/README.md)。

### 我要部署一台新机器

按顺序：

1. [docs/deployment.md](docs/deployment.md) —— 环境准备、依赖、启动参数
2. [docs/models.md](docs/models.md) —— 模型下载与验证
3. [docs/deploy-workflow.md](docs/deploy-workflow.md) —— 代码怎么从开发机发过去
4. [docs/runbook.md](docs/runbook.md) —— 起不来的时候看这里

### 我要改代码

```bash
git log --oneline -5          # 先看现状
cat CONTRIBUTING.md           # 提交与文档规则
# 改完：接口变更同步 api-contract，选型变更加 ADR，验收变更同步 verification
```

---

## 系统组成

```
感知节点 (XIAO ESP32-S3 Sense, 佩戴)   ← 只采集与阈值触发，不做识别
      | Wi-Fi/HTTP，16k 音频分片
      v
边缘服务 (wscf-node .156)              ← KWS + PANNs 声学事件 + ASR + 情绪、加密缓存 7 天
      | 内网 HTTP，事件 JSON
      v
中心 (.142 判级 / .156 数据与 portal)  ← 上下文判级、双模型委员会、分级、台账
      |
      v
值班室控制台 / 声光报警器
```

| 层 | 跑什么 | 当前状态 |
|---|---|---|
| 感知节点 | XIAO ESP32-S3 Sense 固件 | 已到货并联调通过；演示仍用音频文件/麦克风 |
| 边缘服务 | sherpa-onnx KWS（**248 词**）+ PANNs CNN14 声学事件 | 已运行 |
| 中心 | vLLM + LangGraph + FastAPI + portal（admin/screen） | 已运行 |

---

## 前端（2026-12-04 起挪到开发机）

| 应用 | 地址 | 说明 |
|---|---|---|
| 大屏 screen | **http://192.168.1.177:8512** | React 18 + 手写 CSS；监室树 + 实时消息（情绪/声学 chips，无等级）+ 线索卡（等级/依据/上下文/定位）+ 解释面板（7B/4B 双模型结论）+ SSE 秒级刷新 + 音频回听 |
| 实时监控 live | **http://192.168.1.177:8513** | 基线校准 + 实时偏离提示 |

- 代码：web/（pnpm monorepo，React 18 + TS 5.7 + Vite 6）；
- 部署：静态产物 + 开发机网关（scripts/web/dev-gateway.mjs）把 /api 反代到 .156 的 8501/8502，**同源无 CORS**；
- 起停：bash scripts/web/start-gateway.sh [--status|--stop]；
- **交接/维护请看 [docs/frontend-handover.md](docs/frontend-handover.md)**（目录地图、接口、坑、发布与回滚）。

> 生产 .156 由 portal FastAPI 同源托管 8501/8502；开发机网关只是联调入口（见 handover §6）。

---

## 仓库结构

```
README.md              本文件
CONTRIBUTING.md        分支、提交、代码与文档约定
Makefile               常用任务（smoke / center / console / ingest-demo）
requirements.txt       中心依赖
requirements-edge.txt  边缘依赖
app/                   中心服务：FastAPI、LangGraph、适配器、Portal API
edge/                  边缘服务：采集、触发、KWS、AED、加密缓存、上报
web/                   前端 monorepo：apps/admin(8501) · apps/screen(8502) · admin/monitor.html(8503)
scripts/               运维脚本：portal 部署、前端网关、体检、SVN 同步、节点构建
firmware/              感知节点固件（XIAO ESP32-S3 Sense，含 /record 无线采基线）
apps/                  安卓端源码（警务通 APK）
deploy/                systemd 单元与安装脚本
config/                关键词词表、portal.env 等配置资产
sy_data/               现场数据根：设备基线 + 采集档案（不入库，只留 README）
demo-inputs/           演示样例、音频生成、注入器、演示剧本
docs/                  全部工程文档（见下方索引）
edge.yaml.example      边缘配置模板
config.yaml.example    中心配置模板
```

> 运行期/分发目录（均不入库）：`.deploy/`（web-dist、tarball、网关 pid/log）、`.venv/`、`models/`、`data/`、`logs/`、`web/node_modules/`、`.tools/`（离线工具链）。

---

## 文档索引

| 文档 | 内容 | 读者 |
|---|---|---|
| [docs/README.md](docs/README.md) | 文档地图与写作约定 | 全员 |
| [docs/requirements.md](docs/requirements.md) | 原始需求文本 | 背景参考 |
| [docs/architecture.md](docs/architecture.md) | 边界、拓扑、数据流、分级定义、约束 | 全员 |
| [docs/tech-stack.md](docs/tech-stack.md) | 选型、版本、资源预算、MVP 与正式版差异 | 技术 / 评审 |
| [docs/api-contract.md](docs/api-contract.md) | 接口契约（权威） | 研发 |
| [docs/data-model.md](docs/data-model.md) | 数据库结构与留存策略 | 研发 |
| [docs/app-structure.md](docs/app-structure.md) | 中心代码结构与流程图 | 研发 |
| [docs/edge-deployment.md](docs/edge-deployment.md) | 边缘安装与配置 | 实施 |
| [docs/deployment.md](docs/deployment.md) | 环境准备、安装、配置、自检 | 实施 |
| [docs/migration-plan-2026-12-08.md](docs/migration-plan-2026-12-08.md) | 信创迁移：Kylin V10 新中心 .147 现状与方案 | 领导 / 实施 |
| [docs/models.md](docs/models.md) | 模型来源、下载、验证、换源 | 实施 |
| [docs/server-baseline.md](docs/server-baseline.md) | 中心交付基线 | 运维 / 交接 |
| [docs/edge-baseline.md](docs/edge-baseline.md) | 边缘交付基线 | 运维 / 交接 |
| [docs/deploy-workflow.md](docs/deploy-workflow.md) | 分发流程与回滚 | 研发 / 实施 |
| [docs/runbook.md](docs/runbook.md) | 故障排查手册 | 运维 |
| [docs/usage.md](docs/usage.md) | 使用手册与演示流程 | 值班 / 研发 |
| [docs/capability-boundary.md](docs/capability-boundary.md) | 每层能做什么/不能做什么、已实现与未实现清单 | 全员 |
| [docs/push-design.md](docs/push-design.md) | 分级推送设计（5 角色、升级链、安卓端） | 技术 / 评审 |
| [docs/manual-walkthrough.md](docs/manual-walkthrough.md) | 手动逐跳驱动全链路 | 研发 / 实施 |
| [docs/boundary-test-plan.md](docs/boundary-test-plan.md) | 边界测试清单（已执行） | 测试 |
| [docs/dialect-support.md](docs/dialect-support.md) | 方言支持评估（初版） | 技术 / 产品 |
| [docs/dialect-eval-report.md](docs/dialect-eval-report.md) | **方言多方案评测报告**（6 模型、48 条真实样本、选型结论） | 技术 / 产品 |
| [docs/test-plan-2026-11-26.md](docs/test-plan-2026-11-26.md) | **今日测试清单**（已测答案 + 待测项 + 录音清单） | 测试 |
| [docs/changelog.md](docs/changelog.md) | 变更记录 | 全员 |
| [docs/version-control.md](docs/version-control.md) | Git + SVN 并存方案（git 为主、SVN 镜像） | 全员 |
| [docs/slang-library.md](docs/slang-library.md) | 黑话词库维护页（8501 黑话注入 CRUD；仅注释、0 分） | 值班 / 研发 |
| [docs/grading-model.md](docs/grading-model.md) | **分级研判模型 v3**（快慢路径、上下文窗口、因子权重、阈值 65/55/20、封顶、双模型委员会、呈现要求） | 全员 |
| [docs/node-integration.md](docs/node-integration.md) | **感知节点接入协议**（硬件到货对接清单：格式/两级回传/验收用例） | 硬件 / 研发 |
| [docs/performance-tuning.md](docs/performance-tuning.md) | 需要 sudo 的性能调优（vLLM 并发、CPU 绑核） | 运维 |
| [docs/adr/](docs/adr/README.md) | **架构决策记录**（10 篇：技术栈、感知、判断、工程） | 技术 / 评审 |
| [docs/verification.md](docs/verification.md) | 验证矩阵与**自动化测试套件**（`bash scripts/test_all.sh`） | 测试 |
| [docs/review-response-2026-11-27.md](docs/review-response-2026-11-27.md) | 外部审查报告的逐条回应与修复证据 | 技术 / 评审 |
| [docs/roadmap.md](docs/roadmap.md) | 阶段、退出条件、风险登记 | 管理 |
| [docs/research/](docs/research/) | 领域调研材料 | 算法 / 产品 |
| [docs/_archive/](docs/_archive/) | 历史汇报稿，已废弃 | — |

---

## 版本管理

| 项 | 说明 |
|---|---|
| 远程仓库 | **暂无**，只 `commit` 不 `push` |
| 分支 | `master` |
| 提交粒度 | 每个可验证阶段一次提交 |
| 分发方式 | `git bundle` 单文件，本地 → 中心 / 边缘，流程见 [docs/deploy-workflow.md](docs/deploy-workflow.md) |
| 版本校验 | 三端 `git rev-parse HEAD` 必须一致 |

---

## 已知限制

| 项 | 说明 |
|---|---|
| 上下文上限 2048 | 8GB 显存硬边界，LLM 并发受限（现网 `--max-num-seqs 3`，见 ADR-0001） |
| 情绪/抑郁识别 | 只作辅助证据，不作结论；抑郁无现成类别，需自训 |
| 节点接入 | 感知节点已到货并联调通过；演示暂用音频文件 / USB 麦克风 |
| 音频回听 | 由 portal 代理边缘 `/v1/clips` 回放，仅 7 天内；边缘离线/过期不可播（见 edge-deployment §7.2） |
| 未接视频 | 视频联动用预录画面占位 |
| 中间件 | 唯一 PostgreSQL 18.7 / 本地目录 / HTTP |

---

## 合规

- 全链路本地离线，数据不出内网。
- 系统只输出线索与证据，`is_conclusion` 恒为 `false`，不输出结论性判断。
- 边缘音频加密存储 7 天滚动，中心仅存切片与转写文本。
- 线索、台账、审计留存期见 [docs/data-model.md](docs/data-model.md) §2。
- 部署前需确认：模型许可（FunASR/SenseVoice/emotion2vec 为阿里自定义协议，商用需法务确认）、等保要求。
