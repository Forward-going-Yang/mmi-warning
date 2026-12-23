# WSCF 信创迁移：Kylin V10 新中心 .147 现状与方案

状态：方案 v0.2（新中心基础环境与 portal 已就绪，未接生产流量）｜日期：2026-12-08｜责任人：研发组 / 实施组

适用对象：把现网 .156（PostgreSQL + portal + 边缘）与 .142（wscf-api + 7B vLLM）的生产角色迁到新中心 .147。
本文只写已核实的环境与已确定的迁移安排；未确认的硬件价格、性能实测值、工期承诺不写入。

> 口径：现网数字引用仓库内已记录基线（[deployment.md](deployment.md) §0、[tech-stack.md](tech-stack.md)、[server-baseline.md](server-baseline.md)、[models.md](models.md)、[latency-report.md](latency-report.md)）；.147 环境与数据为 2026-12-08 现场核查结果。

---

## 0. 一页摘要

| 项 | 现状 |
|---|---|
| 迁移目标 | 由 .147（海光 C86 32C / 124G / 7.3T，Kylin V10）承担原 .156 + .142 的中心侧角色 |
| 新中心 .147 | Kylin V10（Sword，内核 4.19.90）、Python 3.11.9 venv、PostgreSQL 18.7；portal-admin:8501 / portal-screen:8502 已起；数据库已恢复；**无 GPU**，wscf-api、portal-ingest、边缘未运行 |
| 生产 | 仍为 .156 + .142，流量未切到 .147 |
| 已完成 | 操作系统、Python 运行环境、PostgreSQL 18.7、源码与 web-dist、portal 两个服务、数据库恢复 |
| 未完成 | GPU 与推理栈、wscf-api 运行环境、数据增量同步、验收、生产切换 |
| 结论 | **portal + PG 层已在新中心跑通；GPU 推理层尚未具备**，迁移不能视为完成 |

---

## 1. 目标与范围

### 1.1 目标形态

| 项 | 目标 | 现网对照 |
|---|---|---|
| 主机 | .147 单机承担中心侧全部服务 | 现为 .156（PG/portal/边缘）+ .142（wscf-api/vLLM）两台 |
| OS | 银河麒麟高级服务器操作系统 V10（Kylin V10，Sword） | Arch Linux（两台） |
| 数据库 | PostgreSQL 18.7，库 `wscf_portal`（`core` + `public`） | 同版本，位于 .156 |
| 推理 | 加速卡 + OpenAI 兼容推理端点（卡型/驱动待确认；当前 .147 无 GPU） | RTX 5060 8GB × 2；vLLM 0.34.0 |
| 访问方式 | 内网固定 IP；portal 8501/8502、API 8080、vLLM 8000 端口约定不变 | 内网 192.168.1.0/24 |

### 1.2 迁移边界

**迁**

- 运行环境：Python 3.12 → .147 的 Python 3.11.9 venv（`/opt/wscf/venv`）；
- 依赖与模型：`requirements.txt`、`requirements-edge.txt`、`models/`（约 12 GB）；
- 数据：PostgreSQL `wscf_portal`（`core` 14 表 + `public` 投影）、7 天音频留档、配置与密钥；
- 服务：systemd 单元（`deploy/*.service`）、portal 前端静态产物（web-dist）、防火墙规则。

**不迁**

- 感知节点固件（`EDGE_URL` 不改，避免现场烧录）；
- 业务逻辑、接口契约、判级规则/提示词、黑话语料；
- 开发机 .177 的网关服务（不属于交付形态）。

**允许改**

- 系统包名、绝对路径、DSN、防火墙实现、GPU 推理栈版本与启动参数；应用代码与对外接口不变。

### 1.3 成功标准

| 维度 | 标准 | 依据 |
|---|---|---|
| 功能 | 中心 D-01~D-10、边缘 E-01~E-12、推送 P-01~P-08 全部通过 | [verification.md](verification.md) |
| 判级质量 | 100 条评测集结果逐条对比，不一致项人工复核 | [grading-eval-2026-12-08.md](grading-eval-2026-12-08.md) |
| 延迟 | 与现网基线对比（现网热态 0.93~0.95 s 为已记录基线，不是新机承诺值） | [deployment.md](deployment.md) §0 |
| 稳定性 | 连续 72 h 无人工干预；整机重启后服务自恢复 | 本次新增 |
| 安全 | 端口最小化、账号/权限、审计日志、时间同步 | [server-baseline.md](server-baseline.md) §4 |
| 交付 | 部署手册、回滚手册、演练记录、验收报告 | 本次新增 |

---

## 2. 生产基线（迁移对照，2026-12-08 校验）

| 项 | .156（wscf-node） | .142（xb） |
|---|---|---|
| 硬件 | i7-12700KF 20C / 31 G / 953 G | RTX 5060 8 GB / 20C / 31 G / 938 G |
| OS | Arch Linux | Arch Linux |
| 角色 | PostgreSQL 18.7、portal-admin:8501、portal-screen:8502、portal-ingest、边缘 wscf-edge（KWS / PANNs / SenseVoice / 情绪）、第二 vLLM Qwen3-4B-AWQ:8000 | wscf-api:8080（判级流水线 / 黑话 / 投票）、vLLM Qwen2.5-7B-AWQ:8000 |
| 运行环境 | Python 3.12.16；vLLM 0.34.0 | Python 3.12.16；vLLM 0.34.0；驱动 620.85.02 |
| 数据库 | 唯一 PG 18.7，`wscf_portal`（`core` + `public`） | 直连 .156 PG |
| 判级 | — | `grading.mode=context`；硬信号 9 条（救命/捅死/自杀/想死/杀人了/上吊/烧炭/遗书/约死）；阈值 L1 65 / L2 55 / L3 20；黑话 0 分注释；时间/季节不参与；判级文件与 master 一致（含 `c6a80b6` 的 P0 覆盖） |
| 前端 | portal FastAPI 同源托管 8501/8502 | — |

- 双端点：wscf-api 主端点 `http://127.0.0.1:8000/v1`（.142 的 7B），第二端点 `http://192.168.1.156:8000/v1`（.156 的 4B，reviewers `b,c`）。
- portal 通过 `WSCF_CENTER_API=http://192.168.1.142:8080` 做健康探测与 SSE 代理。

---

## 3. 新中心 .147：已确认环境（2026-12-08）

### 3.1 主机与操作系统

| 项 | 值 |
|---|---|
| 地址 | 192.168.1.147（SSH 用户 `wscf_whpa`） |
| OS | Kylin Linux Advanced Server V10 (Sword) |
| 内核 | `4.19.90-25.16.v2101.ky10.x86_64` |
| glibc | 2.28 |
| CPU | Hygon C86 7380 32-core Processor（x86_64） |
| 内存 | 124 GiB |
| 磁盘 | sda 447 G（系统盘）+ sdb 447 G + sdc 7.3 T（当前挂载点非业务数据目录，迁移前需按数据盘重新规划） |
| 防火墙 / SELinux | firewalld active；SELinux disabled |
| GPU | **无**：仅有 ASPEED 板载显示控制器，无 `nvidia-smi`、无 `/dev/nvidia*` |

### 3.2 运行环境与服务

| 项 | 值 |
|---|---|
| 系统 Python | 3.7.9（未用于业务） |
| 业务 venv | `/opt/wscf/venv`，Python 3.11.9，已装 portal 依赖（fastapi/uvicorn/httpx/psycopg 等）与边缘依赖（sherpa-onnx/onnxruntime 等）；**未装 vLLM/torch/langgraph/funasr 等判级与推理依赖** |
| PostgreSQL | 18.7，服务 `postgresql-18.service`，库 `wscf_portal` |
| 代码与静态产物 | `/opt/wscf/wscf`（源码）、`/opt/wscf/wscf/web-dist/{admin,screen,live}` |
| 已启用服务 | `wscf-portal-admin.service`（8501）、`wscf-portal-screen.service`（8502） |
| 未运行 | wscf-api、portal-ingest、边缘（系统内无对应 unit） |

### 3.3 配置指向（现状）

- `config/config.yaml`：`llm.base_url=http://192.168.1.142:8000/v1`（7B），`llm.secondary.base_url=http://192.168.1.156:8000/v1`（4B）；`db.dsn` 指向本机 `wscf_portal`；`grading.mode=context`。
- `config/portal.env`：`WSCF_CENTER_API=http://192.168.1.142:8080`、`WSCF_EDGE_API=http://192.168.1.156:8765`、`WSCF_PORTAL_DSN` 指向本机。

### 3.4 已验证可用的部分

| 检查 | 结果 |
|---|---|
| portal 8501 健康 | `/api/health` 返回 `{"ok":true,"db":true,...}` |
| portal 8502 页面 | HTTP 200 |
| 大屏 SSE | `GET /api/screen/stream` 返回 `retry: 3000` 与 `event: screen.changed` |
| 监室树 | `GET /api/tree` 返回监区→监室→犯人数据 |
| 数据库恢复 | 快照：`core.events` 1249、`core.transcripts` 1249、`core.clues` 474；`public.message` 1242、`public.verdict` 477、`public.inmate` 7、`public.cell` 1 |

> portal 的 SSE 代理指向生产 .142，因此上面的 `screen.changed` 来自生产中心；这不代表生产节点或边缘已指向 .147。

---

## 4. 与生产的差异 / 剩余工作

| 项 | 生产现状 | .147 现状 | 迁移动作 |
|---|---|---|---|
| GPU | RTX 5060 8 GB × 2 | 无 | 按甲方/厂商确认的卡型安装驱动与加速卡 |
| 推理端点 | vLLM 0.34.0 / Qwen2.5-7B + Qwen3-4B | 未安装 | 在 Kylin + 目标卡上部署 OpenAI 兼容端点，重调参数 |
| wscf-api | .142:8080 运行中 | 未安装 unit / 未运行 | 安装判级依赖、unit，启动并验证 |
| portal | .156:8501/8502 运行中 | 8501/8502 已运行 | 已完成；切换前按最终数据再做一次验证 |
| PostgreSQL | .156:5432，唯一库 | 18.7 已运行，数据已恢复 | 切换前做增量同步与校验 |
| portal-ingest | .156 运行中（core→public 投影） | 未运行 | 切换前启动并核对投影 |
| 边缘 | .156 运行中 | 未部署 | 按最终架构决定是否同机部署 |
| 生产流量 | 走 .156/.142 | 无 | 切换窗口内改入口；未切换前保持现状 |

---

## 5. 迁移方案

### 5.1 已完成（截至 2026-12-08）

1. 安装 Kylin V10、配置网络（192.168.1.147）与 firewalld；
2. 建 Python 3.11.9 venv（`/opt/wscf/venv`）并安装 portal/边缘依赖；
3. 安装 PostgreSQL 18.7，建库 `wscf_portal`，恢复 `core`/`public` 数据；
4. 部署源码与 web-dist 到 `/opt/wscf/wscf`；
5. 启用并启动 `wscf-portal-admin` / `wscf-portal-screen`；
6. 验证 portal 健康、大屏页面、SSE、监室树。

### 5.2 待完成（按依赖顺序）

1. **加速卡与驱动**：卡型、驱动版本、内核兼容由甲方/厂商确认后在 .147 安装；未装卡前不进行本地推理。
2. **推理栈**：在 .147 部署 OpenAI 兼容端点（vLLM 或厂商交付线），跑通 Qwen2.5-7B（必要时保留 4B 双端点）；现有 8 GB 卡参数（`max-model-len 2048`、`max-num-seqs`、TRITON_ATTN、enforce-eager）不能照搬，需按新卡重调。
3. **wscf-api**：安装判级依赖（langgraph/langchain-openai/funasr/FlagEmbedding 等）与 systemd 单元；先用现有 .142/.156 端点验证判级链路，再切换到 .147 本地端点。
4. **portal-ingest**：启动并确认 `core` → `public` 增量投影与生产一致。
5. **数据同步**：切换前按 §5.4 做一次全量 dump/restore 与核对；音频留档目录同步。
6. **验收**：按 §5.5 执行功能、判级、延迟、稳定性与回滚演练。
7. **生产切换**：在甲方确认的窗口内改流量入口；未确认前 .147 保持不接生产流量。

### 5.3 切换与回滚原则

- 生产 .156 / .142 在切换前保持原样运行，不卸载、不格式化；
- .147 先以独立 IP（当前 192.168.1.147）完成验证，再决定切换方式（IP 交换或入口改指，待确认）；
- 回滚：保留 .156 / .142 原服务与数据，停止/改回 .147 的新角色，把流量入口指回旧机；
- 切换与回滚的具体窗口、审批与操作步骤由甲方确认后另出执行单。

### 5.4 数据迁移与校验

- PostgreSQL：`pg_dump -Fc` 全量 → `.147` `pg_restore`；校验 `core`/`public` 表行数、主键集合、抽样 JSON 字段、序列、`core.schema_meta`；
- 音频：7 天留档目录整体 rsync，落盘后按 sha256 抽样；
- 配置与密钥：`config/config.yaml`、`config/portal.env`（600）、`~/.config/wscf/edge.env`、`WSCF_CACHE_KEY`、token 类变量逐项核对，不写入文档；
- 时间：Asia/Shanghai + NTP，切换前后核对。

### 5.5 验收

- 功能：中心 D-01~D-10、边缘 E-01~E-12、推送 P-01~P-08；
- 判级：100 条评测集逐条对比，差异清单闭环；
- portal：8501/8502 200、SSE、监室树、线索/解释面板、音频回听；
- 稳定性：连续 72 h；重启后 PG、portal、wscf-api、vLLM、边缘自恢复；
- 回滚：完成一次实际回滚演练并记录结果。

---

## 6. 风险

| # | 风险 | 应对 |
|---|---|---|
| R1 | GPU 卡型/驱动/推理框架版本未定，卡上 vLLM 适配存在不确定性 | 卡与驱动先书面确认；POC 先跑通最小推理端点再排后续 |
| R2 | Kylin V10 为 glibc 2.28 / 内核 4.19.90，部分新 wheel 可能不可用 | 在 .147 上优先验证 Python 3.11 wheel、torch/vLLM 依赖；必要时使用离线包 |
| R3 | 新机无 GPU 期间无法本地推理 | 验证阶段使用现网 .142/.156 LLM 端点（配置已支持），但生产切换必须在推理端点就绪后 |
| R4 | 数据同步窗口内产生新写入，core/public 不一致 | 切换前冻结写入 → 终量 dump/restore → 校验；回滚保留旧机数据 |
| R5 | 单机集中后无冗余 | 旧机保留、PG 每日备份、切换回滚预案 |
| R6 | 切换窗口/审批未定 | 甲方确认后再定执行时间；未确认不切流量 |

---

## 7. 待确认清单

| 责任方 | 待确认 |
|---|---|
| 甲方 | 加速卡品牌/型号与到货时间；驱动与推理框架版本要求；切换窗口与审批流程；切换方式（IP 交换或入口改指）；性能/判级验收阈值；旧机退役时间 |
| 卡厂 | 目标卡在 Kylin V10 + 内核 4.19.90 上的驱动、推理框架版本与支持承诺；离线安装包与维保 |
| OS 厂 | Kylin V10 的安全基线、离线补丁与包源支持 |
| 我方 | GPU/推理栈验证、wscf-api 部署、数据同步与回滚演练、验收报告 |

---

## 8. 参考文档

- 现网拓扑与服务：[deployment.md](deployment.md) §0、[tech-stack.md](tech-stack.md)、[server-baseline.md](server-baseline.md)
- 数据库与迁移：[pg-only-migration.md](pg-only-migration.md)、[data-model.md](data-model.md)
- 模型清单与离线获取：[models.md](models.md)
- 判级与评测：[grading-model.md](grading-model.md)、[grading-eval-2026-12-08.md](grading-eval-2026-12-08.md)、[latency-report.md](latency-report.md)
- 验收矩阵：[verification.md](verification.md)
