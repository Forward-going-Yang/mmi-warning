# WSCF 监所预警系统 — 性能审计与压榨报告

> 历史存档（2026-12-05 迁移前）；当前拓扑见 [deployment.md](../../deployment.md) §0。

- 执行者：perf-squeeze　·　时间：2026-11-26 16:50–17:20 CST
- 中心机 xb：192.168.1.142（20 核 i7-12700KF / 31.9GB / RTX 5060 8GB）
- 边缘机 uw：192.168.1.164（16 核 i5-12600H / 15.7GB）
- 工作目录：xb:/home/xb/diag2/perf-squeeze/　uw:/home/uw/diag2/perf-squeeze/
- 约束遵守：未重启/停止 sshd、网络、vllm、wscf-api、wscf-console、wscf-edge*；未写生产库；未改生产 venv；未用 GPU（测试台 CUDA_VISIBLE_DEVICES 为空）。

---

## 0. 结论（TL;DR）

**慢在哪：不在 ASR，在 LLM 三员投票的串行 3 次调用。**

| 指标 | 实测值 | 说明 |
|---|---|---|
| 端到端（无竞争，4.4s 切片） | **2067 ms**（P50） | 隔离测试台，同代码/同模型/同机 |
| LLM 三员投票 | **1602 ms = 77.5%** | 3 次串行，单次 534ms |
| ASR（SenseVoice CPU） | **114 ms = 5.5%** | 与「ASR 只占 3.5%」同向（本切片更长，故略高） |
| 情绪推理（emotion2vec） | **214 ms = 10.4%** | 与向量检索并行 |
| 向量检索（bge-m3+FAISS） | 128 ms | 与情绪并行，完全被掩盖 |
| 数据库落库 | **0.19 ms = 0.01%** | 不是瓶颈 |
| 生产日志历史 P50 | **3850 ms** | n=121，见 §3.3 |
| 生产日志历史最小值 | **1970 ms** | ≈ 测试台地板 1916ms，证明地板可信 |

三条可执行结论：

1. **生产 P50 比无竞争地板慢约 1.8s，其中约 1.6s 可由 CPU 隔离回收。** 实测：8 核背景竞争使端到端 +78%，把竞争进程绑到独立核后回到 +4%。机理是 vLLM 逐 token 的 CPU 调度被抢占。
2. **nice 完全无效（±0.3%），taskset / cgroup 隔离有效（回收 ~95% 劣化）。** 但对运行中的非子进程 taskset 被 EPERM 拒绝（无 CAP_SYS_NICE），必须在启动时套 → 进 sudo 清单。
3. **LLM 的真正杠杆是 --max-num-seqs 1→3 + 把 3 次投票改成并发**（估算 −0.8~1.0s），以及启用 --enable-prefix-caching（估算 −0.2~0.25s）。「把三票合并成一次请求」经实测**不划算**（1788ms vs 1732ms，反慢 3%），建议放弃。

---

## 1. 测试方法与数据纪律

### 1.1 为什么不在生产 API 上注入

硬约束是「不写生产库 /home/xb/wscf/data/wscf.db」。而 /v1/events 与 /v1/ingest 都会 insert_event + create_clue 写生产库，因此**没有**对生产 API 做注入压测。替代方案：

- 用同一份代码、同一批模型、同一台机器，把 db.path / media.root / vector.index_dir 重定向到 /home/xb/diag2/perf-squeeze/ 下，跑 app.pipeline.CenterPipeline（scripts/bench_stages.py）。
- 逐阶段计时通过包裹实例方法实现（transcribe / infer / search / chat_json / create_clue / insert_event / notify_clue），**不修改生产代码、不重启服务**。
- 生产侧只读：/v1/health 可读，logs/api.err.log 只读解析。

### 1.2 测试台可信度校验（关键）

| 来源 | 最小值 | P50 |
|---|---|---|
| 生产历史（121 条，含竞争/换页期） | 1.97 s | 3.85 s |
| 测试台（无竞争） | 1.916 s | 2.067 s |

**生产的最小值 1.97s 与测试台地板 1.92–2.01s 吻合**，说明测试台复现的是同一条代码路径的真实成本；生产 P50 的 1.8s 差额是环境（竞争/换页）造成的，不是测试台偏差。

### 1.3 数据纪律与一次污染事件

每次测量记录 loadavg + GPU util。**发生过一次污染并已作废重测**：

- 16:58 另一 agent 的 validate_e2e.py 进程占 GPU 1458MiB / 4.3GB RAM，GPU util 100%，LLM 单次从 540ms 涨到 1280–1450ms，端到端 2.08s → 8.47s。
- 该轮数字全部作废；经 lead 协调（GPU 计时归本任务）后在 GPU util 0% / loadavg<2 的窗口重测。
- 本报告所有数字均标注是否干净窗口；污染对照见 §6.2。

---

## 2. 资源审计

### 2.1 中心机 xb — 进程与服务

| 类别 | 进程 / 服务 | PID | 资源占用 | 判定 | 已处置 | 可回收 |
|---|---|---|---|---|---|---|
| 必需 | sshd（系统） | root | — | **禁碰** | — | — |
| 必需 | NetworkManager / journald / fail2ban / systemd-* | root | ~120MB | 系统基础 | — | — |
| 必需 | vllm.service（vllm + EngineCore） | 757 / 852 | RSS 702M+1.17G，GPU 6.26GB，swap 1.59GB | **禁碰** | — | — |
| 必需 | wscf-api.service（uvicorn:8080） | 19693 | RSS **5.42GB**，74 线程 | **禁碰**（仅可读） | — | — |
| 必需 | wscf-console.service（streamlit:8501） | 11459 | RSS 201MB | **禁碰**（仅可读） | — | — |
| 可关 | btop（交互式监控） | 24859 | RSS 22MB + **swap 21MB** | 可关 | **已 kill** | 22MB RAM + 21MB swap |
| 可关 | watcher.sh（残留评测调度器） | 3094211 | 纯 sleep 轮询 | 可关 | **已 kill** | ~0 CPU |
| 可关 | watcher2.sh（残留评测调度器） | 3706802 | 纯 sleep 轮询 | 可关 | **已 kill** | ~0 CPU |
| 自退 | audit_emotion.py（队友临时任务） | 380230 | 4.3GB RSS / 3 核 / 100% GPU | 非本任务 | 已自行退出，释放 swap 1.26GB | — |

**内存账**：total 31.9GB，used 6.8GB，buff/cache 15.4GB，available 25.1GB；swap 4GB 中用 **1.72GB**，几乎全是 vLLM（EngineCore 1.01GB + vllm 579MB）。清理前曾达 2.98GB，其中 uvicorn 有 **1.26GB 被换出**（生产 API 发生过换页抖动）；该队友进程退出后 uvicorn 的换出页已回收。

### 2.2 中心机 xb — 磁盘可回收

| 项 | 大小 | 说明 | 建议 |
|---|---|---|---|
| ~/.cache/uv | **9.7 GB** | uv 包缓存，可再生 | 可删（不影响已装 venv）；对延迟收益 = 0 |
| /tmp | 157 MB（77 个 xb 文件） | 临时文件 | 可清；收益 = 0 |
| ~/.cache/pip | 182 MB | pip 缓存 | 可删 |
| journal（systemd） | 24 MB | 日志 | 可 vacuum |
| __pycache__ | 11,333 个 .pyc | 加速 import | **不要删** |
| ~/dialect_eval | **24 GB**（FireRedASR2 4.5G、whisper-large-v3 2.9G 等） | 历史评测数据/模型，非本任务 | 由数据 owner 决策 |
| 磁盘水位 | 56G/938G（7%） | — | 无压力 |

### 2.3 边缘机 uw — 进程与服务

| 类别 | 项 | 资源占用 | 判定 | 可回收 |
|---|---|---|---|---|
| 必需 | ssh.service / NetworkManager / resolved | — | **禁碰** | — |
| 必需 | wscf-edge（edge.main） | PID 17693，RSS 650MB，**0.4–0.55 核常驻**，10s 读 480MB / 写 107MB | **禁碰** | 见 2.5 |
| 必需 | wscf-edge-ingest（:8765） | PID 17692，RSS 616MB | **禁碰** | — |
| 用户级可关 | 桌面会话：gnome-shell / Xorg / sogoupinyin / fcitx / evolution-* / tracker-* / snapd-desktop / update-notifier / ding / gsd-* / pulseaudio / goa-daemon | **RSS 合计 1850 MB** | 可关（用户会话，非服务） | **1.85 GB RAM** |
| root 才可关 | bluetooth / cups / cups-browsed / avahi / ModemManager / thermald / udisks2 / upower / switcheroo-control / colord / packagekit / unattended-upgrades / snapd / networkd-dispatcher / kerneloops | 合计约 200–400MB | 边缘盒多为无用 | ~0.3 GB RAM |
| 待业务确认 | tomcat9（Java 435MB）/ MvLogServer（海康日志）/ todeskd（远程）/ docker+containerd / iadscan / machine.service(:9999，3 workers×140MB) / uw_train(.yolo/auto_train.py) | ~1.5 GB | **未动**，归属不明 | 待确认 |

**uw 内存**：total 15.7GB，used 3.0GB（干净时）/ 4.2GB（队友压测时），available 10.9GB；**swap 0 使用**（无内存压力，与 xb 形成对比）。

### 2.4 边缘机 uw — 磁盘

| 项 | 大小 | 建议 |
|---|---|---|
| journal（systemd） | **2.6 GB** | journalctl --vacuum-size=200M（root） |
| ~/.cache | **11 GB** | 可清 |
| /home/uw/wscf/data | 1.3 GB | 边缘切片缓存，按策略轮转 |
| /tmp | 31 MB | 可清 |
| 磁盘水位 | 360G/938G（41%） | 无压力 |

### 2.5 uw 的持续负载来源（设计问题，非残留）

edge.yaml 配置为 audio.source: file + input: demo-inputs/audio/demo-normal.wav + loop: true + realtime: true，即**常驻循环解码一段演示音频**跑 KWS/AED。实测：

- CPU：10s 内 utime 增量 399 ticks（CLK_TCK=100）= **0.4 核持续占用**（top -H 显示 4 线程 33%/27%/20%/20%）。
- 磁盘 IO：10s 内 rchar 480MB（≈48MB/s）、wchar 107MB；syscr 21,858 次。
- 结论：这是**演示模式的固有成本**。真实部署切 mic 后不会持续读盘，但边缘盒仍需为该负载预留约 0.5 核。若为省电/降温可把 loop 改 false 或换更小 demo 音频——但会破坏演示连续性，**未改动**。

---

## 3. 端到端延迟分解（中心 xb）

### 3.1 分解表

基准：load20_clean，20 条事件，glass1.wav 4.4s（生产切片时长 P50=3.45s，同量级）；干净窗口 GPU util 0%、loadavg 1.9。

| # | 阶段 | 实现 | 调用次数 | P50 (ms) | 计入端到端 (ms) | 占比 |
|---|---|---|---|---|---|---|
| 1 | ASR 转写 | SenseVoiceSmall / funasr / **CPU** | 1 | 114.0 | **114.0** | **5.5%** |
| 2 | 情绪推理 | emotion2vec+ base / funasr / **CPU** | 1 | 214.5 | **214.5**（并行段取最大） | **10.4%** |
| 3 | 向量黑话检索 | bge-m3 + FAISS / **CPU** | 1 | 128.2 | 与 2 并行，完全被掩盖 | —（串行则 6.2%） |
| 4 | **LLM 三员投票** | Qwen2.5-7B-AWQ / vLLM / **GPU** | **3（串行）** | 534.2/次 | **1602.5** | **77.5%** |
| 5 | 线索落库 | SQLite WAL create_clue | 1 | 0.19 | 0.19 | 0.01% |
| 6 | 事件入库 | SQLite insert_event | 1 | 0.07 | 0.07 | 0.003% |
| 7 | 证据构建 / 规则判级 / 分级推送 | grading + push_hook | 1 | <1 | <1 | ≈0% |
| 8 | LangGraph 图调度 + 状态合并 + 其余框架开销 | langgraph | — | — | **135.8**（差额） | **6.6%** |
| | **合计** | | | | **2067.2** | **100%** |

说明：节点 2 与 3 由 START 并行发出（_build_graph 中两条 add_edge(START, ...)），故计入 max(214.5, 128.2)=214.5ms。数据库与推送合计 <0.3ms，**不是瓶颈**。

### 3.2 阶段随切片时长的伸缩（重要）

| 切片时长 | 条数 | 端到端 P50 | ASR | 情绪 | LLM（常数） |
|---|---|---|---|---|---|
| 1.53 s（shatter） | 8 | 1958 ms | 66 ms | 84–112 ms | 1733 ms |
| 4.40 s（glass1） | 8 | 2073 ms | 114 ms | 215 ms | 1733 ms |
| 11.63 s（metal） | 4 | 2955 ms | 240 ms | 690 ms | 1733 ms |

**解读**：压测 P95 尖峰（2962ms）完全由 11.6s 长切片造成，不是抖动。情绪推理对长音频超线性（11.6s 是 4.4s 的 2.6 倍，耗时 3.2 倍），因为 emotion2vec 按整句建模。若要压 P95，**缩短上报切片**比优化模型更有效。

### 3.3 生产现状 vs 无竞争地板

生产日志 logs/api.err.log 全部 121 条 cost=：

| 指标 | 值 |
|---|---|
| n | 121 |
| min / P50 / P90 / P95 / max / mean | **1.97 / 3.85 / 6.03 / 6.82 / 9.19 / 4.02 s** |
| 分布 | <2.5s: 22 条；2.5–3s: 26；3–4s: 17；4–5s: 21；**≥5s: 35 条** |

生产 P50 3.85s 比无竞争地板 2.07s 慢 **1.78s**，且 29% 的事件 ≥5s。该差额在 §5.3 被证明可由 CPU 竞争解释。

---
